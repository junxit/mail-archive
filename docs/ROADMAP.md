# Roadmap

How the app gets built: the approach, the steps in order, what can run in parallel, and how each
step gets done. The plan lives here; status lives on the
[GitHub milestones](https://github.com/junxit/mail-archive/milestones).

Before touching code, every session needs three things:

1. **What we're building and why:** [PLAN.md](PLAN.md) has the design, and
   [decisions.md](decisions.md) has the settled decisions. The decisions are binding.
2. **Where the current work fits:** this file.
3. **How to work:** [CONTRIBUTING.md](../CONTRIBUTING.md), plus the ticket's handoff prompt (its
   first comment).

## The approach

Six rules shape the order of the work.

1. **Vault before client, read before write.** Phase 1 builds the read-only vault: sync,
   archiving, per-message state, search, the TUI and the reader. Nothing in Phase 1 can change a
   server ([D9](decisions.md#d9-safety-invariants), invariant 7). Writing to the server arrives in
   Phase 2. Deleting from it comes only in Phase 3, after the vault is proven.
2. **Core first, interface second.** Each capability lands in `mail_archive.core` with its tests,
   and the CLI and TUI drive it ([D6](decisions.md#d6-process-model)). A ticket that adds to the
   TUI builds on core that already exists.
3. **Testable without real mail.**
   - The fake server (#2), the mail generator (#27) and the demo mailbox (#5) make every feature
     testable offline, on every run.
   - Dovecot in CI covers real IMAP ([D14](decisions.md#d14-testing)).
   - Real accounts are needed only for the manual checks at the end of a phase.
4. **One ticket, or one small group, per pull request.** Each ticket is sized for one session,
   and its first comment is a handoff prompt. A pull request may close a small group of tickets
   that change the same code, where this file names the group
   ([D13](decisions.md#d13-tickets-and-workflow)). A blocker in one holds the whole group's merge,
   so a group is formed only from tickets that would land one after another anyway. Agents open
   the pull request and stop, and nothing merges without the owner's approval. An orchestrating
   session can run the tickets and groups in parallel ([ORCHESTRATION.md](ORCHESTRATION.md)).
5. **Safety gates the destructive work.** The archive & delete engine (#14) ships with a
   fault-injection suite. That suite must pass before anything deletes from a real server.
6. **Decisions are settled up front.** Changing one takes a pull request to
   [decisions.md](decisions.md) that the owner approves. It never happens as a workaround inside
   another change.

## The steps

"Builds on" lists the tickets that must be merged first. "Unblocks" lists the tickets that build
on this one, so keep their needs in mind when designing interfaces.

### Phase 1: Read-only vault (P1)

Read your mail, keep your mail, with nothing able to change a server. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#1](https://github.com/junxit/mail-archive/issues/1) | Config, accounts, credentials and logging | Phase 0 | [#3](https://github.com/junxit/mail-archive/issues/3) |
| [#2](https://github.com/junxit/mail-archive/issues/2) | IMAP session protocol, fake server and contract suite | Phase 0 | [#3](https://github.com/junxit/mail-archive/issues/3), [#28](https://github.com/junxit/mail-archive/issues/28) |
| [#27](https://github.com/junxit/mail-archive/issues/27) | Synthetic mail generator | Phase 0 | [#5](https://github.com/junxit/mail-archive/issues/5), [#6](https://github.com/junxit/mail-archive/issues/6) |
| [#45](https://github.com/junxit/mail-archive/issues/45) | Fail on bidirectional control characters in the repository | Phase 0 | nothing yet |
| [#28](https://github.com/junxit/mail-archive/issues/28) | IMAPClient read-only adapter, wire guard and Dovecot harness | [#2](https://github.com/junxit/mail-archive/issues/2) | [#3](https://github.com/junxit/mail-archive/issues/3), [#44](https://github.com/junxit/mail-archive/issues/44), [#46](https://github.com/junxit/mail-archive/issues/46), [#47](https://github.com/junxit/mail-archive/issues/47) |
| [#3](https://github.com/junxit/mail-archive/issues/3) | Sync engine | [#1](https://github.com/junxit/mail-archive/issues/1), [#2](https://github.com/junxit/mail-archive/issues/2), [#28](https://github.com/junxit/mail-archive/issues/28) | [#4](https://github.com/junxit/mail-archive/issues/4), [#56](https://github.com/junxit/mail-archive/issues/56), [#57](https://github.com/junxit/mail-archive/issues/57) |
| [#44](https://github.com/junxit/mail-archive/issues/44) | Ban unguarded network I/O outside the IMAP guard | [#28](https://github.com/junxit/mail-archive/issues/28) | nothing yet |
| [#46](https://github.com/junxit/mail-archive/issues/46) | Log in with non-ASCII passwords through AUTHENTICATE PLAIN | [#28](https://github.com/junxit/mail-archive/issues/28) | [#55](https://github.com/junxit/mail-archive/issues/55), [#167](https://github.com/junxit/mail-archive/issues/167) |
| [#47](https://github.com/junxit/mail-archive/issues/47) | Let Dependabot update the Dovecot test image | [#28](https://github.com/junxit/mail-archive/issues/28) | nothing yet |
| [#4](https://github.com/junxit/mail-archive/issues/4) | .eml vault: writer, archive job, doctor and rebuild-index | [#3](https://github.com/junxit/mail-archive/issues/3) | [#5](https://github.com/junxit/mail-archive/issues/5), [#6](https://github.com/junxit/mail-archive/issues/6), [#66](https://github.com/junxit/mail-archive/issues/66), [#68](https://github.com/junxit/mail-archive/issues/68), [#450](https://github.com/junxit/mail-archive/issues/450) |
| [#55](https://github.com/junxit/mail-archive/issues/55) | Login: honor LOGINDISABLED, keep password_cmd output intact and credentials out of tracebacks | [#46](https://github.com/junxit/mail-archive/issues/46) | [#71](https://github.com/junxit/mail-archive/issues/71), [#167](https://github.com/junxit/mail-archive/issues/167) |
| [#56](https://github.com/junxit/mail-archive/issues/56) | Sync: count a message whose headers can't be read | [#3](https://github.com/junxit/mail-archive/issues/3) | [#62](https://github.com/junxit/mail-archive/issues/62), [#65](https://github.com/junxit/mail-archive/issues/65), [#68](https://github.com/junxit/mail-archive/issues/68) |
| [#57](https://github.com/junxit/mail-archive/issues/57) | One-line fields: replace line breaks in subjects, names and folder names | [#3](https://github.com/junxit/mail-archive/issues/3) | [#62](https://github.com/junxit/mail-archive/issues/62) |
| [#5](https://github.com/junxit/mail-archive/issues/5) | Demo mailbox mode | [#4](https://github.com/junxit/mail-archive/issues/4), [#27](https://github.com/junxit/mail-archive/issues/27) | [#7](https://github.com/junxit/mail-archive/issues/7), [#89](https://github.com/junxit/mail-archive/issues/89), [#245](https://github.com/junxit/mail-archive/issues/245) |
| [#6](https://github.com/junxit/mail-archive/issues/6) | Per-message state and search | [#4](https://github.com/junxit/mail-archive/issues/4), [#27](https://github.com/junxit/mail-archive/issues/27) | [#7](https://github.com/junxit/mail-archive/issues/7), [#78](https://github.com/junxit/mail-archive/issues/78), [#94](https://github.com/junxit/mail-archive/issues/94), [#127](https://github.com/junxit/mail-archive/issues/127), [#158](https://github.com/junxit/mail-archive/issues/158), [#159](https://github.com/junxit/mail-archive/issues/159) |
| [#62](https://github.com/junxit/mail-archive/issues/62) | Hardening: one-line log messages, unreadable replies in the session and bidi controls in generated mail | [#56](https://github.com/junxit/mail-archive/issues/56), [#57](https://github.com/junxit/mail-archive/issues/57) | [#71](https://github.com/junxit/mail-archive/issues/71) |
| [#68](https://github.com/junxit/mail-archive/issues/68) | Sync: read a header row's Message-ID as the vault does | [#4](https://github.com/junxit/mail-archive/issues/4), [#56](https://github.com/junxit/mail-archive/issues/56) | nothing yet |
| [#71](https://github.com/junxit/mail-archive/issues/71) | Login: a CAPABILITY reply imaplib can't read after LOGIN isn't a refused login | [#55](https://github.com/junxit/mail-archive/issues/55), [#62](https://github.com/junxit/mail-archive/issues/62) | nothing yet |
| [#7](https://github.com/junxit/mail-archive/issues/7) | TUI: panes, message list and keys | [#5](https://github.com/junxit/mail-archive/issues/5), [#6](https://github.com/junxit/mail-archive/issues/6) | [#8](https://github.com/junxit/mail-archive/issues/8), [#29](https://github.com/junxit/mail-archive/issues/29), [#30](https://github.com/junxit/mail-archive/issues/30), [#91](https://github.com/junxit/mail-archive/issues/91), [#92](https://github.com/junxit/mail-archive/issues/92), [#93](https://github.com/junxit/mail-archive/issues/93), [#94](https://github.com/junxit/mail-archive/issues/94), [#179](https://github.com/junxit/mail-archive/issues/179) |
| [#29](https://github.com/junxit/mail-archive/issues/29) | TUI actions: archive, search and sync | [#7](https://github.com/junxit/mail-archive/issues/7) | [#9](https://github.com/junxit/mail-archive/issues/9), [#13](https://github.com/junxit/mail-archive/issues/13) |
| [#30](https://github.com/junxit/mail-archive/issues/30) | TUI: settings, add-account, light theme, glyph sets and narrow layout | [#7](https://github.com/junxit/mail-archive/issues/7) | [#34](https://github.com/junxit/mail-archive/issues/34), [#198](https://github.com/junxit/mail-archive/issues/198), [#411](https://github.com/junxit/mail-archive/issues/411) |
| [#8](https://github.com/junxit/mail-archive/issues/8) | Reader: MIME rendering, links and attachments | [#7](https://github.com/junxit/mail-archive/issues/7) | [#9](https://github.com/junxit/mail-archive/issues/9), [#10](https://github.com/junxit/mail-archive/issues/10), [#21](https://github.com/junxit/mail-archive/issues/21), [#33](https://github.com/junxit/mail-archive/issues/33), [#113](https://github.com/junxit/mail-archive/issues/113), [#165](https://github.com/junxit/mail-archive/issues/165), [#279](https://github.com/junxit/mail-archive/issues/279), [#283](https://github.com/junxit/mail-archive/issues/283) |

### Phase 2: Everyday client (P1)

Another try at unreadable headers, a check that a new vault's drive is mounted, matching renumbered or moved mail by its bytes, follow-ups to sync, the config, the demo, the vault, the archive, doctor, search, its bench, the reader and the TUI, the vault bin and its follow-ups, server writes and their follow-ups, conversations and their follow-ups, Explorer and its follow-ups, unified inbox, views and their follow-ups, live updates, logins and their follow-ups, auto-detection, follow-ups to the suite and the bench themselves, and corrections to text that later changes made untrue. Its Lows and polish are in [Later](#later), which gates no phase. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#167](https://github.com/junxit/mail-archive/issues/167) | Tests: check AUTHENTICATE PLAIN keeps the password out of imaplib's command log | [#46](https://github.com/junxit/mail-archive/issues/46), [#55](https://github.com/junxit/mail-archive/issues/55) | [#238](https://github.com/junxit/mail-archive/issues/238) |
| [#65](https://github.com/junxit/mail-archive/issues/65) | Sync: fetch a minimal row's headers again | [#56](https://github.com/junxit/mail-archive/issues/56) | [#136](https://github.com/junxit/mail-archive/issues/136) |
| [#66](https://github.com/junxit/mail-archive/issues/66) | Vault: refuse to make a vault under an unmounted drive | [#4](https://github.com/junxit/mail-archive/issues/4) | [#89](https://github.com/junxit/mail-archive/issues/89) |
| [#78](https://github.com/junxit/mail-archive/issues/78) | State: match archived mail without a Message-ID after a renumbering or a move | [#6](https://github.com/junxit/mail-archive/issues/6) | [#90](https://github.com/junxit/mail-archive/issues/90) |
| [#89](https://github.com/junxit/mail-archive/issues/89) | Demo: skip the mount check for the demo's own vault | [#5](https://github.com/junxit/mail-archive/issues/5), [#66](https://github.com/junxit/mail-archive/issues/66) | nothing yet |
| [#90](https://github.com/junxit/mail-archive/issues/90) | Archive: write no second file for mail already in the vault | [#78](https://github.com/junxit/mail-archive/issues/78) | [#307](https://github.com/junxit/mail-archive/issues/307) |
| [#91](https://github.com/junxit/mail-archive/issues/91) | TUI: remember the scope switch | [#7](https://github.com/junxit/mail-archive/issues/7) | nothing yet |
| [#92](https://github.com/junxit/mail-archive/issues/92) | TUI: list retired accounts' archived mail | [#7](https://github.com/junxit/mail-archive/issues/7) | [#116](https://github.com/junxit/mail-archive/issues/116) |
| [#93](https://github.com/junxit/mail-archive/issues/93) | TUI: exit when the terminal goes away without a hangup | [#7](https://github.com/junxit/mail-archive/issues/7) | [#137](https://github.com/junxit/mail-archive/issues/137) |
| [#94](https://github.com/junxit/mail-archive/issues/94) | TUI: show sender and subject for vault copies the cache doesn't know | [#6](https://github.com/junxit/mail-archive/issues/6), [#7](https://github.com/junxit/mail-archive/issues/7) | [#131](https://github.com/junxit/mail-archive/issues/131) |
| [#113](https://github.com/junxit/mail-archive/issues/113) | Search: index opened mail without locking vault.db | [#8](https://github.com/junxit/mail-archive/issues/8) | [#166](https://github.com/junxit/mail-archive/issues/166) |
| [#127](https://github.com/junxit/mail-archive/issues/127) | Bench: steady the search bench's vault-heavy "has:attachment report" query | [#6](https://github.com/junxit/mail-archive/issues/6) | nothing yet |
| [#131](https://github.com/junxit/mail-archive/issues/131) | TUI: retry a failed start-up index | [#94](https://github.com/junxit/mail-archive/issues/94) | [#219](https://github.com/junxit/mail-archive/issues/219) |
| [#137](https://github.com/junxit/mail-archive/issues/137) | TUI: don't spin when standard input isn't a terminal | [#93](https://github.com/junxit/mail-archive/issues/93) | nothing yet |
| [#198](https://github.com/junxit/mail-archive/issues/198) | Config: place a new setting without tomlkit's private API | [#30](https://github.com/junxit/mail-archive/issues/30) | [#216](https://github.com/junxit/mail-archive/issues/216) |
| [#216](https://github.com/junxit/mail-archive/issues/216) | Config: end the lines an edit adds as a CRLF file's lines end | [#198](https://github.com/junxit/mail-archive/issues/198) | [#288](https://github.com/junxit/mail-archive/issues/288) |
| [#288](https://github.com/junxit/mail-archive/issues/288) | Config: leave a blank line before an account added after a last line with no line break | [#216](https://github.com/junxit/mail-archive/issues/216) | [#345](https://github.com/junxit/mail-archive/issues/345) |
| [#33](https://github.com/junxit/mail-archive/issues/33) | Vault bin: remove from vault, restore and purge | [#8](https://github.com/junxit/mail-archive/issues/8) | [#9](https://github.com/junxit/mail-archive/issues/9), [#20](https://github.com/junxit/mail-archive/issues/20), [#124](https://github.com/junxit/mail-archive/issues/124), [#128](https://github.com/junxit/mail-archive/issues/128), [#129](https://github.com/junxit/mail-archive/issues/129), [#130](https://github.com/junxit/mail-archive/issues/130), [#147](https://github.com/junxit/mail-archive/issues/147), [#148](https://github.com/junxit/mail-archive/issues/148), [#149](https://github.com/junxit/mail-archive/issues/149), [#150](https://github.com/junxit/mail-archive/issues/150), [#220](https://github.com/junxit/mail-archive/issues/220), [#339](https://github.com/junxit/mail-archive/issues/339), [#427](https://github.com/junxit/mail-archive/issues/427) |
| [#9](https://github.com/junxit/mail-archive/issues/9) | Server writes: flags, move, delete, append and undo | [#8](https://github.com/junxit/mail-archive/issues/8), [#29](https://github.com/junxit/mail-archive/issues/29), [#33](https://github.com/junxit/mail-archive/issues/33) | [#14](https://github.com/junxit/mail-archive/issues/14), [#18](https://github.com/junxit/mail-archive/issues/18), [#176](https://github.com/junxit/mail-archive/issues/176), [#177](https://github.com/junxit/mail-archive/issues/177), [#178](https://github.com/junxit/mail-archive/issues/178), [#180](https://github.com/junxit/mail-archive/issues/180), [#203](https://github.com/junxit/mail-archive/issues/203), [#231](https://github.com/junxit/mail-archive/issues/231), [#238](https://github.com/junxit/mail-archive/issues/238), [#265](https://github.com/junxit/mail-archive/issues/265), [#318](https://github.com/junxit/mail-archive/issues/318), [#339](https://github.com/junxit/mail-archive/issues/339), [#386](https://github.com/junxit/mail-archive/issues/386), [#400](https://github.com/junxit/mail-archive/issues/400), [#425](https://github.com/junxit/mail-archive/issues/425), [#453](https://github.com/junxit/mail-archive/issues/453) |
| [#124](https://github.com/junxit/mail-archive/issues/124) | Archive: skip mail removed from the vault | [#33](https://github.com/junxit/mail-archive/issues/33) | [#181](https://github.com/junxit/mail-archive/issues/181) |
| [#128](https://github.com/junxit/mail-archive/issues/128) | TUI: a vault bin view | [#33](https://github.com/junxit/mail-archive/issues/33) | [#181](https://github.com/junxit/mail-archive/issues/181), [#226](https://github.com/junxit/mail-archive/issues/226), [#313](https://github.com/junxit/mail-archive/issues/313) |
| [#129](https://github.com/junxit/mail-archive/issues/129) | Vault bin: remove a selection or a conversation at once | [#33](https://github.com/junxit/mail-archive/issues/33) | [#305](https://github.com/junxit/mail-archive/issues/305), [#316](https://github.com/junxit/mail-archive/issues/316), [#324](https://github.com/junxit/mail-archive/issues/324) |
| [#130](https://github.com/junxit/mail-archive/issues/130) | Vault bin: keep bin entries usable after vault.db is lost | [#33](https://github.com/junxit/mail-archive/issues/33) | [#401](https://github.com/junxit/mail-archive/issues/401), [#403](https://github.com/junxit/mail-archive/issues/403) |
| [#147](https://github.com/junxit/mail-archive/issues/147) | Vault bin: finish a cut-short purge or removal, and say so | [#33](https://github.com/junxit/mail-archive/issues/33) | [#180](https://github.com/junxit/mail-archive/issues/180), [#218](https://github.com/junxit/mail-archive/issues/218), [#324](https://github.com/junxit/mail-archive/issues/324) |
| [#148](https://github.com/junxit/mail-archive/issues/148) | Vault bin: flush each directory a restore or a recovery changes | [#33](https://github.com/junxit/mail-archive/issues/33) | [#201](https://github.com/junxit/mail-archive/issues/201), [#215](https://github.com/junxit/mail-archive/issues/215) |
| [#149](https://github.com/junxit/mail-archive/issues/149) | Vault bin: count an entry that can't be looked at as a problem | [#33](https://github.com/junxit/mail-archive/issues/33) | [#201](https://github.com/junxit/mail-archive/issues/201), [#218](https://github.com/junxit/mail-archive/issues/218), [#343](https://github.com/junxit/mail-archive/issues/343) |
| [#150](https://github.com/junxit/mail-archive/issues/150) | Vault bin: compare twins by hash, not length alone | [#33](https://github.com/junxit/mail-archive/issues/33) | [#215](https://github.com/junxit/mail-archive/issues/215), [#305](https://github.com/junxit/mail-archive/issues/305) |
| [#176](https://github.com/junxit/mail-archive/issues/176) | Server writes: check what Gmail's label stores answer, as a move's is checked | [#9](https://github.com/junxit/mail-archive/issues/9) | [#231](https://github.com/junxit/mail-archive/issues/231), [#232](https://github.com/junxit/mail-archive/issues/232), [#233](https://github.com/junxit/mail-archive/issues/233), [#268](https://github.com/junxit/mail-archive/issues/268), [#306](https://github.com/junxit/mail-archive/issues/306), [#311](https://github.com/junxit/mail-archive/issues/311) |
| [#177](https://github.com/junxit/mail-archive/issues/177) | IMAP guard: refuse a write whose UID set names every message | [#9](https://github.com/junxit/mail-archive/issues/9) | nothing yet |
| [#178](https://github.com/junxit/mail-archive/issues/178) | Safety: widen the AST tripwire that keeps Phase 1 code from writing to a server | [#9](https://github.com/junxit/mail-archive/issues/9) | [#234](https://github.com/junxit/mail-archive/issues/234), [#235](https://github.com/junxit/mail-archive/issues/235), [#238](https://github.com/junxit/mail-archive/issues/238) |
| [#233](https://github.com/junxit/mail-archive/issues/233) | Server writes: never move Gmail mail out of All Mail to put it in a label view | [#176](https://github.com/junxit/mail-archive/issues/176) | [#265](https://github.com/junxit/mail-archive/issues/265), [#268](https://github.com/junxit/mail-archive/issues/268) |
| [#203](https://github.com/junxit/mail-archive/issues/203) | Server writes: confirm a flag change without relying on what a server sends under `.SILENT` | [#9](https://github.com/junxit/mail-archive/issues/9) | [#306](https://github.com/junxit/mail-archive/issues/306), [#308](https://github.com/junxit/mail-archive/issues/308), [#311](https://github.com/junxit/mail-archive/issues/311) |
| [#231](https://github.com/junxit/mail-archive/issues/231) | Server writes: keep a large move or delete from slowing with the square of its size | [#9](https://github.com/junxit/mail-archive/issues/9), [#176](https://github.com/junxit/mail-archive/issues/176) | [#339](https://github.com/junxit/mail-archive/issues/339) |
| [#232](https://github.com/junxit/mail-archive/issues/232) | Server writes: store Gmail labels whose names hold a space, a quote or a non-ASCII character | [#176](https://github.com/junxit/mail-archive/issues/176) | [#355](https://github.com/junxit/mail-archive/issues/355), [#357](https://github.com/junxit/mail-archive/issues/357) |
| [#265](https://github.com/junxit/mail-archive/issues/265) | Sync: clear the dirty mark only if no write set it after the sweep began | [#9](https://github.com/junxit/mail-archive/issues/9), [#233](https://github.com/junxit/mail-archive/issues/233) | [#383](https://github.com/junxit/mail-archive/issues/383) |
| [#306](https://github.com/junxit/mail-archive/issues/306) | Server writes: never move the cached HIGHESTMODSEQ past another client's change | [#176](https://github.com/junxit/mail-archive/issues/176), [#203](https://github.com/junxit/mail-archive/issues/203) | [#400](https://github.com/junxit/mail-archive/issues/400), [#402](https://github.com/junxit/mail-archive/issues/402) |
| [#311](https://github.com/junxit/mail-archive/issues/311) | Server writes: whether to confirm a Gmail label move by a fetch, as a flag change is | [#176](https://github.com/junxit/mail-archive/issues/176), [#203](https://github.com/junxit/mail-archive/issues/203) | [#455](https://github.com/junxit/mail-archive/issues/455) |
| [#339](https://github.com/junxit/mail-archive/issues/339) | Server writes: keep a large plain delete's copies in the vault bin without flushing the disk for each one | [#9](https://github.com/junxit/mail-archive/issues/9), [#33](https://github.com/junxit/mail-archive/issues/33), [#231](https://github.com/junxit/mail-archive/issues/231) | [#427](https://github.com/junxit/mail-archive/issues/427) |
| [#234](https://github.com/junxit/mail-archive/issues/234) | Safety: refuse a writable session in sync, archive and the watchers at run time | [#178](https://github.com/junxit/mail-archive/issues/178) | [#267](https://github.com/junxit/mail-archive/issues/267) |
| [#235](https://github.com/junxit/mail-archive/issues/235) | Tests: catch the lookups by built names that both static tripwires miss | [#178](https://github.com/junxit/mail-archive/issues/178) | [#321](https://github.com/junxit/mail-archive/issues/321) |
| [#321](https://github.com/junxit/mail-archive/issues/321) | Tests: catch built-ins reached by a name the I/O scan can't read, and getmembers() lookups in the read-only scan | [#235](https://github.com/junxit/mail-archive/issues/235) | [#405](https://github.com/junxit/mail-archive/issues/405) |
| [#180](https://github.com/junxit/mail-archive/issues/180) | Vault bin: record a cut-short purge on disk, in a vault migration | [#9](https://github.com/junxit/mail-archive/issues/9), [#147](https://github.com/junxit/mail-archive/issues/147) | [#284](https://github.com/junxit/mail-archive/issues/284), [#322](https://github.com/junxit/mail-archive/issues/322) |
| [#201](https://github.com/junxit/mail-archive/issues/201) | Vault bin: flush the deletes a purge or a discard makes before recording them | [#148](https://github.com/junxit/mail-archive/issues/148), [#149](https://github.com/junxit/mail-archive/issues/149) | [#284](https://github.com/junxit/mail-archive/issues/284) |
| [#215](https://github.com/junxit/mail-archive/issues/215) | Vault bin: restore past a rewritten twin, never wait on a FIFO, and flush the directories a move finds | [#148](https://github.com/junxit/mail-archive/issues/148), [#150](https://github.com/junxit/mail-archive/issues/150) | [#307](https://github.com/junxit/mail-archive/issues/307), [#309](https://github.com/junxit/mail-archive/issues/309) |
| [#218](https://github.com/junxit/mail-archive/issues/218) | Doctor: carry on past what it can't read, and say what the next bin command does with each entry | [#147](https://github.com/junxit/mail-archive/issues/147), [#149](https://github.com/junxit/mail-archive/issues/149) | [#284](https://github.com/junxit/mail-archive/issues/284), [#343](https://github.com/junxit/mail-archive/issues/343) |
| [#220](https://github.com/junxit/mail-archive/issues/220) | Vault bin: what a confirmed removal does once its server copy has moved to Trash | [#33](https://github.com/junxit/mail-archive/issues/33) | [#305](https://github.com/junxit/mail-archive/issues/305) |
| [#226](https://github.com/junxit/mail-archive/issues/226) | Vault bin: say a bin job is running before asking, and snapshot the screen at 80x24 | [#128](https://github.com/junxit/mail-archive/issues/128) | [#283](https://github.com/junxit/mail-archive/issues/283) |
| [#284](https://github.com/junxit/mail-archive/issues/284) | Vault bin: say what a purge whose flush failed did, and when the next bin command ends it | [#180](https://github.com/junxit/mail-archive/issues/180), [#201](https://github.com/junxit/mail-archive/issues/201), [#218](https://github.com/junxit/mail-archive/issues/218) | [#372](https://github.com/junxit/mail-archive/issues/372), [#373](https://github.com/junxit/mail-archive/issues/373) |
| [#309](https://github.com/junxit/mail-archive/issues/309) | Vault: never wait on a FIFO at the vault's marker, and take a removed file's size and hash from one read | [#215](https://github.com/junxit/mail-archive/issues/215) | [#375](https://github.com/junxit/mail-archive/issues/375), [#376](https://github.com/junxit/mail-archive/issues/376) |
| [#313](https://github.com/junxit/mail-archive/issues/313) | Tests: find the bin screen's empty-bin words wherever a long path wraps their line | [#128](https://github.com/junxit/mail-archive/issues/128) | nothing yet |
| [#10](https://github.com/junxit/mail-archive/issues/10) | Conversations: JWZ threading and thread view | [#8](https://github.com/junxit/mail-archive/issues/8) | [#11](https://github.com/junxit/mail-archive/issues/11), [#12](https://github.com/junxit/mail-archive/issues/12), [#19](https://github.com/junxit/mail-archive/issues/19), [#22](https://github.com/junxit/mail-archive/issues/22), [#103](https://github.com/junxit/mail-archive/issues/103), [#104](https://github.com/junxit/mail-archive/issues/104), [#114](https://github.com/junxit/mail-archive/issues/114), [#115](https://github.com/junxit/mail-archive/issues/115), [#116](https://github.com/junxit/mail-archive/issues/116), [#136](https://github.com/junxit/mail-archive/issues/136), [#157](https://github.com/junxit/mail-archive/issues/157), [#160](https://github.com/junxit/mail-archive/issues/160), [#165](https://github.com/junxit/mail-archive/issues/165), [#359](https://github.com/junxit/mail-archive/issues/359) |
| [#11](https://github.com/junxit/mail-archive/issues/11) | Explorer: browse by date, sender and conversation | [#10](https://github.com/junxit/mail-archive/issues/10) | [#161](https://github.com/junxit/mail-archive/issues/161), [#162](https://github.com/junxit/mail-archive/issues/162), [#163](https://github.com/junxit/mail-archive/issues/163), [#181](https://github.com/junxit/mail-archive/issues/181), [#229](https://github.com/junxit/mail-archive/issues/229) |
| [#12](https://github.com/junxit/mail-archive/issues/12) | Unified inbox, account colors and saved views | [#10](https://github.com/junxit/mail-archive/issues/10) | [#17](https://github.com/junxit/mail-archive/issues/17), [#23](https://github.com/junxit/mail-archive/issues/23), [#32](https://github.com/junxit/mail-archive/issues/32), [#132](https://github.com/junxit/mail-archive/issues/132), [#135](https://github.com/junxit/mail-archive/issues/135), [#163](https://github.com/junxit/mail-archive/issues/163), [#319](https://github.com/junxit/mail-archive/issues/319), [#404](https://github.com/junxit/mail-archive/issues/404) |
| [#161](https://github.com/junxit/mail-archive/issues/161) | Explorer: page a big level, and count in vault in its first read | [#11](https://github.com/junxit/mail-archive/issues/11) | [#204](https://github.com/junxit/mail-archive/issues/204), [#227](https://github.com/junxit/mail-archive/issues/227), [#228](https://github.com/junxit/mail-archive/issues/228), [#275](https://github.com/junxit/mail-archive/issues/275), [#285](https://github.com/junxit/mail-archive/issues/285), [#317](https://github.com/junxit/mail-archive/issues/317) |
| [#162](https://github.com/junxit/mail-archive/issues/162) | Explorer: a wide date span exceeds SQLite's 500-term compound SELECT | [#11](https://github.com/junxit/mail-archive/issues/11) | [#275](https://github.com/junxit/mail-archive/issues/275), [#282](https://github.com/junxit/mail-archive/issues/282), [#347](https://github.com/junxit/mail-archive/issues/347) |
| [#163](https://github.com/junxit/mail-archive/issues/163) | Explorer: browse All Inboxes and a saved view | [#11](https://github.com/junxit/mail-archive/issues/11), [#12](https://github.com/junxit/mail-archive/issues/12) | [#317](https://github.com/junxit/mail-archive/issues/317), [#319](https://github.com/junxit/mail-archive/issues/319), [#399](https://github.com/junxit/mail-archive/issues/399) |
| [#204](https://github.com/junxit/mail-archive/issues/204) | Explorer: don't let a page read land on a level a reload replaced | [#161](https://github.com/junxit/mail-archive/issues/161) | nothing yet |
| [#227](https://github.com/junxit/mail-archive/issues/227) | Explorer: count in vault with fewer lookups for a level of dates or senders | [#161](https://github.com/junxit/mail-archive/issues/161) | [#347](https://github.com/junxit/mail-archive/issues/347), [#351](https://github.com/junxit/mail-archive/issues/351) |
| [#282](https://github.com/junxit/mail-archive/issues/282) | Explorer: put mail at the calendar's edges in its date groups, and read December 9999's days | [#162](https://github.com/junxit/mail-archive/issues/162) | [#374](https://github.com/junxit/mail-archive/issues/374) |
| [#347](https://github.com/junxit/mail-archive/issues/347) | Explorer: count a month's or a day's groups by their own dates, not their parent's | [#162](https://github.com/junxit/mail-archive/issues/162), [#227](https://github.com/junxit/mail-archive/issues/227) | [#399](https://github.com/junxit/mail-archive/issues/399) |
| [#374](https://github.com/junxit/mail-archive/issues/374) | Explorer: start 9999-12-31 where the local zone starts it, in search's after: and before: too, and show its dates in the List | [#282](https://github.com/junxit/mail-archive/issues/282) | [#424](https://github.com/junxit/mail-archive/issues/424) |
| [#103](https://github.com/junxit/mail-archive/issues/103) | Conversations: thread vault copies the header cache has no row for | [#10](https://github.com/junxit/mail-archive/issues/10) | [#157](https://github.com/junxit/mail-archive/issues/157), [#158](https://github.com/junxit/mail-archive/issues/158), [#159](https://github.com/junxit/mail-archive/issues/159), [#160](https://github.com/junxit/mail-archive/issues/160), [#230](https://github.com/junxit/mail-archive/issues/230) |
| [#157](https://github.com/junxit/mail-archive/issues/157) | Conversations: thread Gmail vault-only copies by X-GM-THRID | [#10](https://github.com/junxit/mail-archive/issues/10), [#103](https://github.com/junxit/mail-archive/issues/103) | [#354](https://github.com/junxit/mail-archive/issues/354) |
| [#158](https://github.com/junxit/mail-archive/issues/158) | Search: mail-archive search threads what it indexes | [#6](https://github.com/junxit/mail-archive/issues/6), [#103](https://github.com/junxit/mail-archive/issues/103) | [#224](https://github.com/junxit/mail-archive/issues/224), [#289](https://github.com/junxit/mail-archive/issues/289), [#340](https://github.com/junxit/mail-archive/issues/340) |
| [#159](https://github.com/junxit/mail-archive/issues/159) | Search: is:needs-reply counts a reply that is only in the vault | [#6](https://github.com/junxit/mail-archive/issues/6), [#103](https://github.com/junxit/mail-archive/issues/103) | [#223](https://github.com/junxit/mail-archive/issues/223) |
| [#160](https://github.com/junxit/mail-archive/issues/160) | Conversations: compute VAULT_THREAD once per row | [#10](https://github.com/junxit/mail-archive/issues/10), [#103](https://github.com/junxit/mail-archive/issues/103) | [#230](https://github.com/junxit/mail-archive/issues/230), [#285](https://github.com/junxit/mail-archive/issues/285) |
| [#230](https://github.com/junxit/mail-archive/issues/230) | Bench: time the list on a Gmail-shaped corpus and a new cache.db, then test a vault row's label first | [#103](https://github.com/junxit/mail-archive/issues/103), [#160](https://github.com/junxit/mail-archive/issues/160) | [#371](https://github.com/junxit/mail-archive/issues/371), [#379](https://github.com/junxit/mail-archive/issues/379) |
| [#371](https://github.com/junxit/mail-archive/issues/371) | CI: give the bench job 30 minutes | [#230](https://github.com/junxit/mail-archive/issues/230) | [#409](https://github.com/junxit/mail-archive/issues/409) |
| [#409](https://github.com/junxit/mail-archive/issues/409) | CI: split the test job into parallel shards, list its slowest tests, and limit its time | [#371](https://github.com/junxit/mail-archive/issues/371) | [#426](https://github.com/junxit/mail-archive/issues/426), [#428](https://github.com/junxit/mail-archive/issues/428) |
| [#114](https://github.com/junxit/mail-archive/issues/114) | Conversations: build a long thread's cards lazily | [#10](https://github.com/junxit/mail-archive/issues/10) | [#133](https://github.com/junxit/mail-archive/issues/133), [#134](https://github.com/junxit/mail-archive/issues/134), [#164](https://github.com/junxit/mail-archive/issues/164) |
| [#115](https://github.com/junxit/mail-archive/issues/115) | TUI: shorten garbage-collection pauses on the UI thread | [#10](https://github.com/junxit/mail-archive/issues/10) | [#164](https://github.com/junxit/mail-archive/issues/164), [#166](https://github.com/junxit/mail-archive/issues/166) |
| [#116](https://github.com/junxit/mail-archive/issues/116) | Retired accounts: search and threads from the vault alone | [#10](https://github.com/junxit/mail-archive/issues/10), [#92](https://github.com/junxit/mail-archive/issues/92) | [#223](https://github.com/junxit/mail-archive/issues/223), [#224](https://github.com/junxit/mail-archive/issues/224), [#312](https://github.com/junxit/mail-archive/issues/312), [#344](https://github.com/junxit/mail-archive/issues/344), [#348](https://github.com/junxit/mail-archive/issues/348), [#354](https://github.com/junxit/mail-archive/issues/354) |
| [#223](https://github.com/junxit/mail-archive/issues/223) | Search: count a retired account's own address as me | [#116](https://github.com/junxit/mail-archive/issues/116), [#159](https://github.com/junxit/mail-archive/issues/159) | [#348](https://github.com/junxit/mail-archive/issues/348) |
| [#224](https://github.com/junxit/mail-archive/issues/224) | Retired accounts: thread their copies in rethread() too, and prefer the open folder's copy | [#116](https://github.com/junxit/mail-archive/issues/116), [#158](https://github.com/junxit/mail-archive/issues/158) | [#312](https://github.com/junxit/mail-archive/issues/312) |
| [#289](https://github.com/junxit/mail-archive/issues/289) | TUI: gather search results into conversations | [#158](https://github.com/junxit/mail-archive/issues/158) | [#340](https://github.com/junxit/mail-archive/issues/340), [#359](https://github.com/junxit/mail-archive/issues/359) |
| [#359](https://github.com/junxit/mail-archive/issues/359) | TUI: keep the cursor on an expanded conversation's row when the list is read again | [#10](https://github.com/junxit/mail-archive/issues/10), [#289](https://github.com/junxit/mail-archive/issues/289) | [#382](https://github.com/junxit/mail-archive/issues/382) |
| [#133](https://github.com/junxit/mail-archive/issues/133) | Conversations: bound a j/k step's UI-thread time, and keep a hidden card's folds | [#114](https://github.com/junxit/mail-archive/issues/114) | [#202](https://github.com/junxit/mail-archive/issues/202) |
| [#134](https://github.com/junxit/mail-archive/issues/134) | Conversations: a scroll bar for the whole conversation | [#114](https://github.com/junxit/mail-archive/issues/114) | [#222](https://github.com/junxit/mail-archive/issues/222), [#273](https://github.com/junxit/mail-archive/issues/273) |
| [#222](https://github.com/junxit/mail-archive/issues/222) | Conversations: Home and End in one move, a k step without a full layout, and the place kept | [#134](https://github.com/junxit/mail-archive/issues/134) | [#281](https://github.com/junxit/mail-archive/issues/281), [#287](https://github.com/junxit/mail-archive/issues/287), [#315](https://github.com/junxit/mail-archive/issues/315), [#358](https://github.com/junxit/mail-archive/issues/358), [#377](https://github.com/junxit/mail-archive/issues/377), [#378](https://github.com/junxit/mail-archive/issues/378), [#411](https://github.com/junxit/mail-archive/issues/411) |
| [#164](https://github.com/junxit/mail-archive/issues/164) | Conversations: fewer widgets per card | [#114](https://github.com/junxit/mail-archive/issues/114), [#115](https://github.com/junxit/mail-archive/issues/115) | [#315](https://github.com/junxit/mail-archive/issues/315), [#398](https://github.com/junxit/mail-archive/issues/398) |
| [#281](https://github.com/junxit/mail-archive/issues/281) | Conversations: make the first or last message current on Home and End | [#222](https://github.com/junxit/mail-archive/issues/222) | [#358](https://github.com/junxit/mail-archive/issues/358) |
| [#287](https://github.com/junxit/mail-archive/issues/287) | Conversations: find a j step's card from the card above it, and draft a report for Textual | [#222](https://github.com/junxit/mail-archive/issues/222) | [#377](https://github.com/junxit/mail-archive/issues/377), [#378](https://github.com/junxit/mail-archive/issues/378) |
| [#315](https://github.com/junxit/mail-archive/issues/315) | Conversations: reuse a body's widgets by kind, and test the cards' hidden-anchor fallback and light theme | [#164](https://github.com/junxit/mail-archive/issues/164), [#222](https://github.com/junxit/mail-archive/issues/222) | [#398](https://github.com/junxit/mail-archive/issues/398) |
| [#398](https://github.com/junxit/mail-archive/issues/398) | TUI: draw the message list's and Explorer's muted text in the theme's muted color, not white | [#164](https://github.com/junxit/mail-archive/issues/164), [#315](https://github.com/junxit/mail-archive/issues/315) | [#423](https://github.com/junxit/mail-archive/issues/423) |
| [#423](https://github.com/junxit/mail-archive/issues/423) | TUI: draw the message list's and Explorer's cursor and selected rows in their own shades, so their text, marks and state glyphs read | [#398](https://github.com/junxit/mail-archive/issues/398) | [#456](https://github.com/junxit/mail-archive/issues/456) |
| [#202](https://github.com/junxit/mail-archive/issues/202) | Bench: make the j/k step bench's bound relative to its runner | [#133](https://github.com/junxit/mail-archive/issues/133) | [#240](https://github.com/junxit/mail-archive/issues/240), [#273](https://github.com/junxit/mail-archive/issues/273), [#274](https://github.com/junxit/mail-archive/issues/274), [#275](https://github.com/junxit/mail-archive/issues/275) |
| [#136](https://github.com/junxit/mail-archive/issues/136) | Conversations: thread a minimal row by its own header | [#10](https://github.com/junxit/mail-archive/issues/10), [#65](https://github.com/junxit/mail-archive/issues/65) | [#242](https://github.com/junxit/mail-archive/issues/242), [#244](https://github.com/junxit/mail-archive/issues/244) |
| [#242](https://github.com/junxit/mail-archive/issues/242) | Conversations: thread a Gmail minimal row by X-GM-THRID, and one cached before 0010 by its header | [#136](https://github.com/junxit/mail-archive/issues/136) | [#244](https://github.com/junxit/mail-archive/issues/244) |
| [#132](https://github.com/junxit/mail-archive/issues/132) | TUI: reopen All Inboxes or a view where the TUI was left | [#12](https://github.com/junxit/mail-archive/issues/12) | [#225](https://github.com/junxit/mail-archive/issues/225) |
| [#135](https://github.com/junxit/mail-archive/issues/135) | Views: unique names ignoring case beyond ASCII | [#12](https://github.com/junxit/mail-archive/issues/12) | [#217](https://github.com/junxit/mail-archive/issues/217) |
| [#217](https://github.com/junxit/mail-archive/issues/217) | Views: refuse a name with an invisible format character | [#135](https://github.com/junxit/mail-archive/issues/135) | [#352](https://github.com/junxit/mail-archive/issues/352) |
| [#225](https://github.com/junxit/mail-archive/issues/225) | TUI: Esc from a view gives back what was under it, or an empty list | [#132](https://github.com/junxit/mail-archive/issues/132) | nothing yet |
| [#165](https://github.com/junxit/mail-archive/issues/165) | Tests: steady the suite's flakes under load | [#8](https://github.com/junxit/mail-archive/issues/8), [#10](https://github.com/junxit/mail-archive/issues/10) | [#179](https://github.com/junxit/mail-archive/issues/179), [#240](https://github.com/junxit/mail-archive/issues/240), [#245](https://github.com/junxit/mail-archive/issues/245), [#270](https://github.com/junxit/mail-archive/issues/270), [#387](https://github.com/junxit/mail-archive/issues/387) |
| [#166](https://github.com/junxit/mail-archive/issues/166) | Bench: measure the locks indexing and syncing take | [#113](https://github.com/junxit/mail-archive/issues/113), [#115](https://github.com/junxit/mail-archive/issues/115) | [#240](https://github.com/junxit/mail-archive/issues/240), [#241](https://github.com/junxit/mail-archive/issues/241) |
| [#179](https://github.com/junxit/mail-archive/issues/179) | TUI: survive the reader's handlers running at start-up and on cancellation | [#7](https://github.com/junxit/mail-archive/issues/7), [#165](https://github.com/junxit/mail-archive/issues/165) | [#237](https://github.com/junxit/mail-archive/issues/237) |
| [#181](https://github.com/junxit/mail-archive/issues/181) | Text: correct six claims that later changes made untrue | [#11](https://github.com/junxit/mail-archive/issues/11), [#124](https://github.com/junxit/mail-archive/issues/124), [#128](https://github.com/junxit/mail-archive/issues/128) | [#353](https://github.com/junxit/mail-archive/issues/353) |
| [#237](https://github.com/junxit/mail-archive/issues/237) | TUI: end quietly when a quit cancels a vault bin read, an attachment save or a view save | [#179](https://github.com/junxit/mail-archive/issues/179) | [#279](https://github.com/junxit/mail-archive/issues/279) |
| [#240](https://github.com/junxit/mail-archive/issues/240) | Bench: bound the GC bench's moments relative to its runner, and mend run_apart()'s timeouts | [#165](https://github.com/junxit/mail-archive/issues/165), [#166](https://github.com/junxit/mail-archive/issues/166), [#202](https://github.com/junxit/mail-archive/issues/202) | [#274](https://github.com/junxit/mail-archive/issues/274) |
| [#241](https://github.com/junxit/mail-archive/issues/241) | Locks: keep a big archive plan and a sync's threading from holding up opened mail | [#166](https://github.com/junxit/mail-archive/issues/166) | [#406](https://github.com/junxit/mail-archive/issues/406), [#439](https://github.com/junxit/mail-archive/issues/439) |
| [#245](https://github.com/junxit/mail-archive/issues/245) | Tests: steady the demo's signal test, and the tests that fail under load | [#5](https://github.com/junxit/mail-archive/issues/5), [#165](https://github.com/junxit/mail-archive/issues/165) | [#276](https://github.com/junxit/mail-archive/issues/276), [#277](https://github.com/junxit/mail-archive/issues/277) |
| [#273](https://github.com/junxit/mail-archive/issues/273) | Bench: let one slow move pass the drag bench, bound its median, and recalibrate the reference | [#134](https://github.com/junxit/mail-archive/issues/134), [#202](https://github.com/junxit/mail-archive/issues/202) | [#356](https://github.com/junxit/mail-archive/issues/356), [#408](https://github.com/junxit/mail-archive/issues/408) |
| [#274](https://github.com/junxit/mail-archive/issues/274) | Bench: bound the objects the GC bench's collections walk, time the reference beside them, and give its processes timeouts | [#202](https://github.com/junxit/mail-archive/issues/202), [#240](https://github.com/junxit/mail-archive/issues/240) | [#408](https://github.com/junxit/mail-archive/issues/408) |
| [#276](https://github.com/junxit/mail-archive/issues/276) | TUI: hand each worker a function, never a coroutine object | [#245](https://github.com/junxit/mail-archive/issues/245) | [#310](https://github.com/junxit/mail-archive/issues/310) |
| [#411](https://github.com/junxit/mail-archive/issues/411) | Tests: steady the CI flakes: a picked theme, End's return, the keys screen, and the lock and thumb-move benches | [#30](https://github.com/junxit/mail-archive/issues/30), [#222](https://github.com/junxit/mail-archive/issues/222) | [#439](https://github.com/junxit/mail-archive/issues/439) |
| [#439](https://github.com/junxit/mail-archive/issues/439) | Bench: steady the lock bench's indexing bound, and the thumb-move and j/k step bounds, on CI's runners | [#241](https://github.com/junxit/mail-archive/issues/241), [#411](https://github.com/junxit/mail-archive/issues/411) | [#457](https://github.com/junxit/mail-archive/issues/457), [#458](https://github.com/junxit/mail-archive/issues/458) |
| [#13](https://github.com/junxit/mail-archive/issues/13) | Live updates: IDLE and periodic sync | [#29](https://github.com/junxit/mail-archive/issues/29) | [#25](https://github.com/junxit/mail-archive/issues/25), [#112](https://github.com/junxit/mail-archive/issues/112), [#151](https://github.com/junxit/mail-archive/issues/151), [#400](https://github.com/junxit/mail-archive/issues/400) |
| [#112](https://github.com/junxit/mail-archive/issues/112) | Live updates: skip a refused login, own threads for watchers | [#13](https://github.com/junxit/mail-archive/issues/13) | [#125](https://github.com/junxit/mail-archive/issues/125), [#126](https://github.com/junxit/mail-archive/issues/126), [#151](https://github.com/junxit/mail-archive/issues/151), [#152](https://github.com/junxit/mail-archive/issues/152), [#153](https://github.com/junxit/mail-archive/issues/153), [#154](https://github.com/junxit/mail-archive/issues/154), [#156](https://github.com/junxit/mail-archive/issues/156), [#326](https://github.com/junxit/mail-archive/issues/326) |
| [#125](https://github.com/junxit/mail-archive/issues/125) | Live updates: don't log in to open mail for an account whose login was refused | [#112](https://github.com/junxit/mail-archive/issues/112) | [#152](https://github.com/junxit/mail-archive/issues/152), [#155](https://github.com/junxit/mail-archive/issues/155), [#156](https://github.com/junxit/mail-archive/issues/156) |
| [#126](https://github.com/junxit/mail-archive/issues/126) | Live updates: restart a watcher that ended for a missing password | [#112](https://github.com/junxit/mail-archive/issues/112) | [#221](https://github.com/junxit/mail-archive/issues/221), [#236](https://github.com/junxit/mail-archive/issues/236), [#239](https://github.com/junxit/mail-archive/issues/239) |
| [#151](https://github.com/junxit/mail-archive/issues/151) | Archive: don't log in with a password the server refused | [#13](https://github.com/junxit/mail-archive/issues/13), [#112](https://github.com/junxit/mail-archive/issues/112) | nothing yet |
| [#152](https://github.com/junxit/mail-archive/issues/152) | Logins: read an account's password once while its login is refused | [#112](https://github.com/junxit/mail-archive/issues/112), [#125](https://github.com/junxit/mail-archive/issues/125) | [#236](https://github.com/junxit/mail-archive/issues/236), [#346](https://github.com/junxit/mail-archive/issues/346) |
| [#153](https://github.com/junxit/mail-archive/issues/153) | Live updates: say a login our own code refused is ours | [#112](https://github.com/junxit/mail-archive/issues/112) | [#271](https://github.com/junxit/mail-archive/issues/271) |
| [#154](https://github.com/junxit/mail-archive/issues/154) | Live updates: a status note while a server says `[UNAVAILABLE]` | [#112](https://github.com/junxit/mail-archive/issues/112) | [#323](https://github.com/junxit/mail-archive/issues/323), [#326](https://github.com/junxit/mail-archive/issues/326), [#384](https://github.com/junxit/mail-archive/issues/384) |
| [#155](https://github.com/junxit/mail-archive/issues/155) | Reader: open the shown message again once a refusal ends | [#125](https://github.com/junxit/mail-archive/issues/125) | [#266](https://github.com/junxit/mail-archive/issues/266), [#270](https://github.com/junxit/mail-archive/issues/270), [#271](https://github.com/junxit/mail-archive/issues/271) |
| [#156](https://github.com/junxit/mail-archive/issues/156) | Logins: avoid two refused logins at start-up | [#112](https://github.com/junxit/mail-archive/issues/112), [#125](https://github.com/junxit/mail-archive/issues/125) | [#238](https://github.com/junxit/mail-archive/issues/238), [#239](https://github.com/junxit/mail-archive/issues/239), [#320](https://github.com/junxit/mail-archive/issues/320), [#342](https://github.com/junxit/mail-archive/issues/342) |
| [#221](https://github.com/junxit/mail-archive/issues/221) | Live updates: name an account waiting for its password, and end the wait at any login that works | [#126](https://github.com/junxit/mail-archive/issues/126) | [#328](https://github.com/junxit/mail-archive/issues/328) |
| [#236](https://github.com/junxit/mail-archive/issues/236) | Logins: read an account's password once while it can't be read | [#126](https://github.com/junxit/mail-archive/issues/126), [#152](https://github.com/junxit/mail-archive/issues/152) | [#266](https://github.com/junxit/mail-archive/issues/266), [#272](https://github.com/junxit/mail-archive/issues/272) |
| [#238](https://github.com/junxit/mail-archive/issues/238) | Logins: log in to write through RefusedLogins, as every other login does | [#9](https://github.com/junxit/mail-archive/issues/9), [#156](https://github.com/junxit/mail-archive/issues/156), [#167](https://github.com/junxit/mail-archive/issues/167), [#178](https://github.com/junxit/mail-archive/issues/178) | [#318](https://github.com/junxit/mail-archive/issues/318), [#320](https://github.com/junxit/mail-archive/issues/320), [#328](https://github.com/junxit/mail-archive/issues/328) |
| [#239](https://github.com/junxit/mail-archive/issues/239) | Logins: end a stopped watcher's wait for its turn at once | [#126](https://github.com/junxit/mail-archive/issues/126), [#156](https://github.com/junxit/mail-archive/issues/156) | [#342](https://github.com/junxit/mail-archive/issues/342), [#346](https://github.com/junxit/mail-archive/issues/346) |
| [#266](https://github.com/junxit/mail-archive/issues/266) | Reader: open the shown message again once its account's password can be had | [#155](https://github.com/junxit/mail-archive/issues/155), [#236](https://github.com/junxit/mail-archive/issues/236) | [#350](https://github.com/junxit/mail-archive/issues/350), [#407](https://github.com/junxit/mail-archive/issues/407) |
| [#270](https://github.com/junxit/mail-archive/issues/270) | Conversations: fetch a message once when a re-read cuts its conversation's opening short | [#155](https://github.com/junxit/mail-archive/issues/155), [#165](https://github.com/junxit/mail-archive/issues/165) | [#387](https://github.com/junxit/mail-archive/issues/387) |
| [#271](https://github.com/junxit/mail-archive/issues/271) | Logins: say a login mail-archive never sent as its own, and test the reader's reopen after one | [#153](https://github.com/junxit/mail-archive/issues/153), [#155](https://github.com/junxit/mail-archive/issues/155) | [#385](https://github.com/junxit/mail-archive/issues/385) |
| [#272](https://github.com/junxit/mail-archive/issues/272) | Reader: whether to name ctrl+r for a password that can't be had | [#236](https://github.com/junxit/mail-archive/issues/236) | nothing yet |
| [#318](https://github.com/junxit/mail-archive/issues/318) | Reader: mark a message read once as it opens, so U sticks, and not while its account's login is refused | [#9](https://github.com/junxit/mail-archive/issues/9), [#238](https://github.com/junxit/mail-archive/issues/238) | [#404](https://github.com/junxit/mail-archive/issues/404), [#407](https://github.com/junxit/mail-archive/issues/407) |
| [#320](https://github.com/junxit/mail-archive/issues/320) | Logins: wait for an account's login turn before taking the vault's lock, and require a write's password | [#156](https://github.com/junxit/mail-archive/issues/156), [#238](https://github.com/junxit/mail-archive/issues/238) | [#386](https://github.com/junxit/mail-archive/issues/386), [#410](https://github.com/junxit/mail-archive/issues/410) |
| [#326](https://github.com/junxit/mail-archive/issues/326) | Live updates: have a watcher try again on its own after [UNAVAILABLE], and report that state itself | [#112](https://github.com/junxit/mail-archive/issues/112), [#154](https://github.com/junxit/mail-archive/issues/154) | [#384](https://github.com/junxit/mail-archive/issues/384), [#385](https://github.com/junxit/mail-archive/issues/385) |
| [#346](https://github.com/junxit/mail-archive/issues/346) | Logins: have refuses() read the password again when the login it waited for is refused | [#152](https://github.com/junxit/mail-archive/issues/152), [#239](https://github.com/junxit/mail-archive/issues/239) | [#410](https://github.com/junxit/mail-archive/issues/410) |
| [#386](https://github.com/junxit/mail-archive/issues/386) | Reader: keep a message's read mark when a sync, or another job, holds the vault's lock | [#9](https://github.com/junxit/mail-archive/issues/9), [#320](https://github.com/junxit/mail-archive/issues/320) | [#425](https://github.com/junxit/mail-archive/issues/425), [#440](https://github.com/junxit/mail-archive/issues/440), [#454](https://github.com/junxit/mail-archive/issues/454) |
| [#404](https://github.com/junxit/mail-archive/issues/404) | Reader: keep an is:unread search or view from marking every hit read, one after another, with no key pressed | [#12](https://github.com/junxit/mail-archive/issues/12), [#318](https://github.com/junxit/mail-archive/issues/318) | nothing yet |
| [#407](https://github.com/junxit/mail-archive/issues/407) | Reader: keep a read mark owed while another write runs, and start none while the account's password can't be had | [#266](https://github.com/junxit/mail-archive/issues/266), [#318](https://github.com/junxit/mail-archive/issues/318) | [#440](https://github.com/junxit/mail-archive/issues/440), [#454](https://github.com/junxit/mail-archive/issues/454) |
| [#400](https://github.com/junxit/mail-archive/issues/400) | Live updates: rename vault files for the flag changes a watcher's sync reads, as a sweep does | [#9](https://github.com/junxit/mail-archive/issues/9), [#13](https://github.com/junxit/mail-archive/issues/13), [#306](https://github.com/junxit/mail-archive/issues/306) | [#420](https://github.com/junxit/mail-archive/issues/420), [#432](https://github.com/junxit/mail-archive/issues/432) |
| [#420](https://github.com/junxit/mail-archive/issues/420) | Vault: rename a file later when a sync found the vault busy, in the sync job, the CLI and the watcher | [#400](https://github.com/junxit/mail-archive/issues/400) | [#430](https://github.com/junxit/mail-archive/issues/430), [#431](https://github.com/junxit/mail-archive/issues/431), [#432](https://github.com/junxit/mail-archive/issues/432), [#433](https://github.com/junxit/mail-archive/issues/433) |
| [#34](https://github.com/junxit/mail-archive/issues/34) | Server auto-detection | [#30](https://github.com/junxit/mail-archive/issues/30) | [#107](https://github.com/junxit/mail-archive/issues/107) |

### Phase 3: Clear the server safely (P1)

The journaled archive & delete engine, bulk operations, the backup mirror, export and import, restore and archive-everything. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#14](https://github.com/junxit/mail-archive/issues/14) | Journaled archive & delete engine | [#9](https://github.com/junxit/mail-archive/issues/9) | [#15](https://github.com/junxit/mail-archive/issues/15), [#31](https://github.com/junxit/mail-archive/issues/31), [#451](https://github.com/junxit/mail-archive/issues/451), [#452](https://github.com/junxit/mail-archive/issues/452), [#453](https://github.com/junxit/mail-archive/issues/453) |
| [#15](https://github.com/junxit/mail-archive/issues/15) | Bulk operations and archive & delete in the TUI | [#14](https://github.com/junxit/mail-archive/issues/14) | [#16](https://github.com/junxit/mail-archive/issues/16) |
| [#16](https://github.com/junxit/mail-archive/issues/16) | Backup mirror | [#15](https://github.com/junxit/mail-archive/issues/15) | nothing yet |
| [#17](https://github.com/junxit/mail-archive/issues/17) | Export and import: MBOX and .eml | [#12](https://github.com/junxit/mail-archive/issues/12) | [#448](https://github.com/junxit/mail-archive/issues/448), [#449](https://github.com/junxit/mail-archive/issues/449), [#450](https://github.com/junxit/mail-archive/issues/450) |
| [#31](https://github.com/junxit/mail-archive/issues/31) | Restore to the server and archive-everything mode | [#14](https://github.com/junxit/mail-archive/issues/14) | nothing yet |

### Phase 4: Compose (P1)

Identities, SMTP and the outbox with undo send; SMTP auto-detection; compose and reply; drafts. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#18](https://github.com/junxit/mail-archive/issues/18) | Identities, SMTP and the outbox | [#9](https://github.com/junxit/mail-archive/issues/9) | [#19](https://github.com/junxit/mail-archive/issues/19), [#26](https://github.com/junxit/mail-archive/issues/26), [#107](https://github.com/junxit/mail-archive/issues/107) |
| [#107](https://github.com/junxit/mail-archive/issues/107) | Auto-detect SMTP servers | [#18](https://github.com/junxit/mail-archive/issues/18), [#34](https://github.com/junxit/mail-archive/issues/34) | nothing yet |
| [#19](https://github.com/junxit/mail-archive/issues/19) | Compose, reply and forward | [#10](https://github.com/junxit/mail-archive/issues/10), [#18](https://github.com/junxit/mail-archive/issues/18) | [#20](https://github.com/junxit/mail-archive/issues/20), [#24](https://github.com/junxit/mail-archive/issues/24) |
| [#20](https://github.com/junxit/mail-archive/issues/20) | Drafts | [#19](https://github.com/junxit/mail-archive/issues/19), [#33](https://github.com/junxit/mail-archive/issues/33) | nothing yet |

### Phase 5: Optional extras (P2)

Pick in any order once each ticket's dependencies are merged. Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#21](https://github.com/junxit/mail-archive/issues/21) | Link safety, sender checks and tracker badges | [#8](https://github.com/junxit/mail-archive/issues/8) | nothing yet |
| [#22](https://github.com/junxit/mail-archive/issues/22) | Chat view | [#10](https://github.com/junxit/mail-archive/issues/10) | nothing yet |
| [#104](https://github.com/junxit/mail-archive/issues/104) | Conversations: a setting for JWZ's subject fallback | [#10](https://github.com/junxit/mail-archive/issues/10) | nothing yet |
| [#23](https://github.com/junxit/mail-archive/issues/23) | Insights | [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
| [#24](https://github.com/junxit/mail-archive/issues/24) | Contacts | [#19](https://github.com/junxit/mail-archive/issues/19) | nothing yet |
| [#32](https://github.com/junxit/mail-archive/issues/32) | Tags and Auto Tags | [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
| [#25](https://github.com/junxit/mail-archive/issues/25) | Background sync service and Network Activity | [#13](https://github.com/junxit/mail-archive/issues/13) | nothing yet |
| [#26](https://github.com/junxit/mail-archive/issues/26) | OAuth2 sign-in: Microsoft 365, Outlook.com and Gmail | [#18](https://github.com/junxit/mail-archive/issues/18) | nothing yet |

### Later

[Later](https://github.com/junxit/mail-archive/milestone/6) holds the Lows and polish found during
the phases. Under [D13](decisions.md#d13-tickets-and-workflow)'s filing rule it gates no phase: its
tickets are built when the owner schedules them, and keep the `P1` or `P2` label of what they belong
to. The owner's triage of 2026-12-06 moved most of these here from Phase 2, and the owner filed the
others here; the last column gives the reason for each. Rows are in build order.

| # | Ticket | Builds on | Unblocks | Why it waits |
|---|---|---|---|---|
| [#219](https://github.com/junxit/mail-archive/issues/219) | TUI: retry the indexing after an archive's own fails, or one fails unexpectedly | [#131](https://github.com/junxit/mail-archive/issues/131) | nothing yet | Only after a failure; the next start indexes again |
| [#345](https://github.com/junxit/mail-archive/issues/345) | Config: keep a file's layout when another table splits its accounts | [#288](https://github.com/junxit/mail-archive/issues/288) | nothing yet | An unusual layout; the data stays intact |
| [#268](https://github.com/junxit/mail-archive/issues/268) | Server writes: store no label a Gmail message has already, so undo never takes it off | [#176](https://github.com/junxit/mail-archive/issues/176), [#233](https://github.com/junxit/mail-archive/issues/233) | [#455](https://github.com/junxit/mail-archive/issues/455) | Only without CONDSTORE, or with a Gmail reply not seen yet; folded into #311's Scope (the owner, 2026-12-11), so it closes when #311's pull request merges |
| [#308](https://github.com/junxit/mail-archive/issues/308) | Server writes: owe no MODSEQ in a folder that keeps none, and name a flag test for what it checks | [#203](https://github.com/junxit/mail-archive/issues/203) | nothing yet | Not seen on a supported provider (review: Low) |
| [#355](https://github.com/junxit/mail-archive/issues/355) | Server writes: refuse an empty Gmail label before anything is sent, and read a backslash-led or NIL label back as its name | [#232](https://github.com/junxit/mail-archive/issues/232) | nothing yet | No such label seen on Gmail |
| [#357](https://github.com/junxit/mail-archive/issues/357) | Server writes: take back a Gmail label move's earlier stores when Gmail refuses a later one | [#232](https://github.com/junxit/mail-archive/issues/232) | nothing yet | Waits for the owner's check of #232; no refusal seen |
| [#455](https://github.com/junxit/mail-archive/issues/455) | Server writes: fetch a Gmail label move's labels before its stores, so that its undo goes by the server, not a list out of date | [#268](https://github.com/junxit/mail-archive/issues/268), [#311](https://github.com/junxit/mail-archive/issues/311) | nothing yet | Only a label or a star changed elsewhere since the last sync (review: Low) |
| [#383](https://github.com/junxit/mail-archive/issues/383) | Sync: sweep an account soon after a move or a delete marks it, and say in search's note that mail may only have moved | [#265](https://github.com/junxit/mail-archive/issues/265) | nothing yet | "Unknown" fails safe for up to `sync_minutes` |
| [#402](https://github.com/junxit/mail-archive/issues/402) | Sync: keep a sync's CHANGEDSINCE from putting back a write's earlier flags, and apply a large one in batches | [#306](https://github.com/junxit/mail-archive/issues/306) | nothing yet | A window of about 1 ms, which the next sync mends; with #400, the file's name too |
| [#427](https://github.com/junxit/mail-archive/issues/427) | Vault bin: leave out a plain delete's copy whose folder level is too long for a directory, and clear one left moving | [#33](https://github.com/junxit/mail-archive/issues/33), [#339](https://github.com/junxit/mail-archive/issues/339) | nothing yet | Only a folder level too long for a directory; nothing is lost (review: Low) |
| [#451](https://github.com/junxit/mail-archive/issues/451) | Archive & delete: delete mail for good on Gmail where the account opted in, by expunging it from Trash | [#14](https://github.com/junxit/mail-archive/issues/14) | nothing yet | Fails safe: the mail stays in Gmail's Trash, which empties in about 30 days |
| [#453](https://github.com/junxit/mail-archive/issues/453) | Server writes: have a plain delete expunge where the account opted in, as D9 says, rather than always move it to Trash | [#9](https://github.com/junxit/mail-archive/issues/9), [#14](https://github.com/junxit/mail-archive/issues/14) | nothing yet | Fails safe: the mail stays in Trash, and `u` puts it back |
| [#267](https://github.com/junxit/mail-archive/issues/267) | Safety: refuse a writable session in the reader's foreground connection at run time | [#234](https://github.com/junxit/mail-archive/issues/234) | nothing yet | A safety net: nothing hands the reader a writable session |
| [#405](https://github.com/junxit/mail-archive/issues/405) | Tests: catch the other routes to the built-ins in the I/O scan, and attributes found by value in the read-only scan | [#321](https://github.com/junxit/mail-archive/issues/321) | nothing yet | Test-only hardening |
| [#283](https://github.com/junxit/mail-archive/issues/283) | TUI: fit the link list and the attachment dialog at 80x24, and say one older bin entry in the singular | [#8](https://github.com/junxit/mail-archive/issues/8), [#226](https://github.com/junxit/mail-archive/issues/226) | nothing yet | Layout; the link's confirmation shows the URL |
| [#305](https://github.com/junxit/mail-archive/issues/305) | Vault bin: stop a removal once the file its question said stays no longer holds the bytes | [#129](https://github.com/junxit/mail-archive/issues/129), [#150](https://github.com/junxit/mail-archive/issues/150), [#220](https://github.com/junxit/mail-archive/issues/220) | nothing yet | Needs two instances and twins from before #90 (review: Low) |
| [#307](https://github.com/junxit/mail-archive/issues/307) | Archive: link mail only to a vault file that holds its bytes on the disk | [#90](https://github.com/junxit/mail-archive/issues/90), [#215](https://github.com/junxit/mail-archive/issues/215) | nothing yet | Needs files changed outside the app; PLAN has #14 verify on disk |
| [#452](https://github.com/junxit/mail-archive/issues/452) | Archive & delete: have the check of a vault file against the disk read the disk on macOS, not pages already cached | [#14](https://github.com/junxit/mail-archive/issues/14) | nothing yet | Needs a disk that changes a file's bytes behind the file system; none seen |
| [#316](https://github.com/junxit/mail-archive/issues/316) | Vault bin: say what R takes on the keys screen, and show a long removal's progress | [#129](https://github.com/junxit/mail-archive/issues/129) | nothing yet | Wording and progress |
| [#322](https://github.com/junxit/mail-archive/issues/322) | Vault bin: name an entry held back from a cut-short purge once, not at every purge | [#180](https://github.com/junxit/mail-archive/issues/180) | nothing yet | Repetition |
| [#324](https://github.com/junxit/mail-archive/issues/324) | Vault bin: record a removal of several files before it starts, and say at the next start what went and what stayed | [#129](https://github.com/junxit/mail-archive/issues/129), [#147](https://github.com/junxit/mail-archive/issues/147) | nothing yet | Reports only; nothing is lost. The owner asked for it on 2026-12-05 |
| [#343](https://github.com/junxit/mail-archive/issues/343) | Vault bin: say why a restore refuses an entry a crash left unsettled, as doctor does | [#149](https://github.com/junxit/mail-archive/issues/149), [#218](https://github.com/junxit/mail-archive/issues/218) | nothing yet | Only after a crash |
| [#372](https://github.com/junxit/mail-archive/issues/372) | Vault bin: name a purge a recovery finished even when the command then fails, and word a cut-short move or restore as an error may leave it | [#284](https://github.com/junxit/mail-archive/issues/284) | nothing yet | Wording on a rare error |
| [#373](https://github.com/junxit/mail-archive/issues/373) | Server writes: name in a plain delete's note the vault bin purges its recovery finished | [#284](https://github.com/junxit/mail-archive/issues/284) | nothing yet | Rare, and the log has it |
| [#375](https://github.com/junxit/mail-archive/issues/375) | Vault: tell a marker that isn't a regular file from no vault, wherever the marker is looked at | [#309](https://github.com/junxit/mail-archive/issues/309) | nothing yet | Only a FIFO, a directory or a link at the marker |
| [#376](https://github.com/junxit/mail-archive/issues/376) | Vault bin: check that a file moved into the bin is the one measured, before the move is recorded | [#309](https://github.com/junxit/mail-archive/issues/309) | nothing yet | A race with another program (review: Low) |
| [#401](https://github.com/junxit/mail-archive/issues/401) | Vault bin: write older entries' records in batches within a purge's deadline, and have doctor name each entry a lost vault.db would lose | [#130](https://github.com/junxit/mail-archive/issues/130) | nothing yet | Once, after the upgrade (review: Low) |
| [#403](https://github.com/junxit/mail-archive/issues/403) | Vault bin: restore an entry over its own row that a backup brought back marked missing, and clear a record a crash left beside no file | [#130](https://github.com/junxit/mail-archive/issues/130) | nothing yet | Only after a backup's restore or a crash |
| [#228](https://github.com/junxit/mail-archive/issues/228) | Explorer: count a sender level once, and reload a long level in bounded reads | [#161](https://github.com/junxit/mail-archive/issues/161) | nothing yet | Speed |
| [#229](https://github.com/junxit/mail-archive/issues/229) | Explorer: keep the cursor's message in a group's messages | [#11](https://github.com/junxit/mail-archive/issues/11) | nothing yet | Polish |
| [#317](https://github.com/junxit/mail-archive/issues/317) | Explorer: read a page of a view's conversations without finding every row's conversation | [#161](https://github.com/junxit/mail-archive/issues/161), [#163](https://github.com/junxit/mail-archive/issues/163) | nothing yet | Speed |
| [#351](https://github.com/junxit/mail-archive/issues/351) | State: count in vault with fewer lookups in the List's header and search, and on a level's vault side | [#227](https://github.com/junxit/mail-archive/issues/227) | nothing yet | Speed |
| [#399](https://github.com/junxit/mail-archive/issues/399) | Explorer: seek a view's date groups by their own ranges when its query bounds INTERNALDATE with before: or after: | [#163](https://github.com/junxit/mail-archive/issues/163), [#347](https://github.com/junxit/mail-archive/issues/347) | nothing yet | Speed |
| [#424](https://github.com/junxit/mail-archive/issues/424) | Archive: take 0001-01-01 and 9999-12-31 in --after and --before, and show the moments the local zone dates 0001-01-01 | [#374](https://github.com/junxit/mail-archive/issues/374) | nothing yet | Only the calendar's first and last days; fails safe |
| [#285](https://github.com/junxit/mail-archive/issues/285) | Explorer: work a copy's thread out once per row in a level read to its end, and check every statement's plan | [#160](https://github.com/junxit/mail-archive/issues/160), [#161](https://github.com/junxit/mail-archive/issues/161) | nothing yet | Speed |
| [#379](https://github.com/junxit/mail-archive/issues/379) | Conversations: test a Gmail view's label before a server row's leader test, and have the list bench print versions() | [#230](https://github.com/junxit/mail-archive/issues/230) | nothing yet | Speed |
| [#426](https://github.com/junxit/mail-archive/issues/426) | CI: build the shards' timings from several runs, run the shards with -W error, and keep only failed tests' temporary directories | [#409](https://github.com/junxit/mail-archive/issues/409) | [#459](https://github.com/junxit/mail-archive/issues/459) | Costs CI's wait and the disk, not a user; scheduled by the owner on 2026-12-11 |
| [#428](https://github.com/junxit/mail-archive/issues/428) | Tests: make the fast suite's twelve slowest tests quicker without checking less | [#409](https://github.com/junxit/mail-archive/issues/409) | nothing yet | Costs CI's time, not a user |
| [#459](https://github.com/junxit/mail-archive/issues/459) | CI: make the shards' timings again for the test files added since #426, and have --shard name the files the table doesn't list | [#426](https://github.com/junxit/mail-archive/issues/426) | nothing yet | Costs CI's time, not a user; best after #444 merges |
| [#312](https://github.com/junxit/mail-archive/issues/312) | Retired accounts: never advise a sync in search's note on one, and keep its copies' threads once its id is listed again | [#116](https://github.com/junxit/mail-archive/issues/116), [#224](https://github.com/junxit/mail-archive/issues/224) | nothing yet | Only a retired account added again |
| [#340](https://github.com/junxit/mail-archive/issues/340) | Bench: time the TUI's search page of 400 hits, gathered into conversations | [#158](https://github.com/junxit/mail-archive/issues/158), [#289](https://github.com/junxit/mail-archive/issues/289) | nothing yet | A new bench |
| [#344](https://github.com/junxit/mail-archive/issues/344) | Search: take a retired account's id in mail-archive search --account | [#116](https://github.com/junxit/mail-archive/issues/116) | nothing yet | The command line, retired accounts only |
| [#348](https://github.com/junxit/mail-archive/issues/348) | Retired accounts: give the TUI's search every retired record, not only the sidebar's | [#116](https://github.com/junxit/mail-archive/issues/116), [#223](https://github.com/junxit/mail-archive/issues/223) | nothing yet | Only retired accounts with no copies left |
| [#354](https://github.com/junxit/mail-archive/issues/354) | Archive: say in the TUI what an archive filled in, and fill in a retired Gmail account's conversation ids | [#116](https://github.com/junxit/mail-archive/issues/116), [#157](https://github.com/junxit/mail-archive/issues/157) | nothing yet | Fails safe (review: Low) |
| [#382](https://github.com/junxit/mail-archive/issues/382) | TUI: show an expanded conversation as expanded after a flag change, and keep it expanded wherever a re-read moves its row | [#359](https://github.com/junxit/mail-archive/issues/359) | nothing yet | Cosmetic; its read-mark case is in #404 |
| [#358](https://github.com/junxit/mail-archive/issues/358) | Conversations: keep the current message in view after End while its conversation's bodies arrive | [#222](https://github.com/junxit/mail-archive/issues/222), [#281](https://github.com/junxit/mail-archive/issues/281) | nothing yet | Not a regression (review: Low) |
| [#377](https://github.com/junxit/mail-archive/issues/377) | Conversations: find a step's card without laying out the whole screen when the current card is scrolled out of view | [#222](https://github.com/junxit/mail-archive/issues/222), [#287](https://github.com/junxit/mail-archive/issues/287) | nothing yet | Speed |
| [#378](https://github.com/junxit/mail-archive/issues/378) | Conversations: drop CardLine.refresh() and both of _card_top()'s branches once a Textual release makes them unneeded | [#222](https://github.com/junxit/mail-archive/issues/222), [#287](https://github.com/junxit/mail-archive/issues/287) | nothing yet | Waits for a Textual release; cleanup |
| [#244](https://github.com/junxit/mail-archive/issues/244) | Conversations: date a minimal row by its Date header, and count its reply in is:needs-reply | [#136](https://github.com/junxit/mail-archive/issues/136), [#242](https://github.com/junxit/mail-archive/issues/242) | nothing yet | Only rows with unreadable headers |
| [#319](https://github.com/junxit/mail-archive/issues/319) | Views: list a view in the scope shown and past its newest 400 hits, and say what v and S do on one | [#12](https://github.com/junxit/mail-archive/issues/12), [#163](https://github.com/junxit/mail-archive/issues/163) | nothing yet | By design since #12; Explorer shows every hit |
| [#352](https://github.com/junxit/mail-archive/issues/352) | Views: allow the subdivision flags in a name, and compare names without the characters that don't show | [#217](https://github.com/junxit/mail-archive/issues/217) | nothing yet | Unusual names |
| [#456](https://github.com/junxit/mail-archive/issues/456) | TUI: give a selected row a shade or hue of its own beside the unfocused cursor's, and set the sidebar's cursor shades beside the list's | [#423](https://github.com/junxit/mail-archive/issues/423) | nothing yet | The look only; the marks and the pane's border tell them apart (review: Lows) |
| [#275](https://github.com/junxit/mail-archive/issues/275) | Bench: bound Explorer's year level relative to its runner | [#161](https://github.com/junxit/mail-archive/issues/161), [#162](https://github.com/junxit/mail-archive/issues/162), [#202](https://github.com/junxit/mail-archive/issues/202) | nothing yet | Not a known flake; about 330 ms since #227 |
| [#277](https://github.com/junxit/mail-archive/issues/277) | Tests: read every notification through said(), and check that drawn() keeps settled's conditions | [#245](https://github.com/junxit/mail-archive/issues/245) | nothing yet | Preventive; no CI flake traced to it |
| [#279](https://github.com/junxit/mail-archive/issues/279) | Reader: save an attachment whole or not at all, even while the run ends | [#8](https://github.com/junxit/mail-archive/issues/8), [#237](https://github.com/junxit/mail-archive/issues/237) | nothing yet | Only a signal during quit (review: Low) |
| [#310](https://github.com/junxit/mail-archive/issues/310) | TUI: keep a worker's arguments out of its description, and have later() refuse a coroutine object | [#276](https://github.com/junxit/mail-archive/issues/276) | nothing yet | Speed, and a guard against a coding slip |
| [#353](https://github.com/junxit/mail-archive/issues/353) | Text: correct three more claims, on retired folders, removed mail and a Gmail archive's count | [#181](https://github.com/junxit/mail-archive/issues/181) | nothing yet | Wording (review: Low) |
| [#356](https://github.com/junxit/mail-archive/issues/356) | Bench: fail the fast suite on a Textual or Rich release the reference wasn't timed with | [#273](https://github.com/junxit/mail-archive/issues/273) | nothing yet | Adds a gate; speeds nothing |
| [#406](https://github.com/junxit/mail-archive/issues/406) | Locks: keep an archive plan's fill-in and roll-forward from holding up opened mail | [#241](https://github.com/junxit/mail-archive/issues/241) | nothing yet | Only after rebuild-index or a cut-short plan |
| [#408](https://github.com/junxit/mail-archive/issues/408) | Bench: name the runner's CPU beside the versions the benches print, and set the GC bench's SHARE below what a lost freeze reads | [#273](https://github.com/junxit/mail-archive/issues/273), [#274](https://github.com/junxit/mail-archive/issues/274) | nothing yet | Diagnostics; fails no CI run |
| [#457](https://github.com/junxit/mail-archive/issues/457) | Bench: re-check the lock bench's STALLED share on more slow-disk runners, bound the plan's commits, and see a slowness of the first pass only | [#439](https://github.com/junxit/mail-archive/issues/439) | nothing yet | Waits for three slow-disk bench jobs since #442; bench-only |
| [#323](https://github.com/junxit/mail-archive/issues/323) | Logins: say a server can't check logins just now, not that it refused the login, wherever [UNAVAILABLE] is quoted | [#154](https://github.com/junxit/mail-archive/issues/154) | nothing yet | Only during a server's outage |
| [#328](https://github.com/junxit/mail-archive/issues/328) | Live updates: end a password wait and its note at any login that works, a write's too, and cut an offline wait short | [#221](https://github.com/junxit/mail-archive/issues/221), [#238](https://github.com/junxit/mail-archive/issues/238) | nothing yet | Status-bar timing; recovery after an outage |
| [#342](https://github.com/junxit/mail-archive/issues/342) | Logins: stop the reader's and jobs' logins as the app ends, and cut a watcher's short once sent | [#156](https://github.com/junxit/mail-archive/issues/156), [#239](https://github.com/junxit/mail-archive/issues/239) | nothing yet | Quitting can wait up to 30 s |
| [#350](https://github.com/junxit/mail-archive/issues/350) | Reader: open the shown message again once its account is added again, and as ctrl+r's sweep of it ends | [#266](https://github.com/junxit/mail-archive/issues/266) | nothing yet | Rare |
| [#384](https://github.com/junxit/mail-archive/issues/384) | Live updates: put off a watcher's next try after a sweep's [UNAVAILABLE], and say offline when a sweep can't reach the server | [#154](https://github.com/junxit/mail-archive/issues/154), [#326](https://github.com/junxit/mail-archive/issues/326) | nothing yet | Only during outages |
| [#385](https://github.com/junxit/mail-archive/issues/385) | Logins: check an address standing in for the username as a username is checked, and say Refused can be mail-archive's own | [#271](https://github.com/junxit/mail-archive/issues/271), [#326](https://github.com/junxit/mail-archive/issues/326) | nothing yet | Only a hand-edited config |
| [#410](https://github.com/junxit/mail-archive/issues/410) | Archive: leave out only the account whose password can't be read, and have a retry resume its job, heed a stop and read no password for nothing | [#320](https://github.com/junxit/mail-archive/issues/320), [#346](https://github.com/junxit/mail-archive/issues/346) | nothing yet | Only a password that can't be read (review: Lows) |
| [#387](https://github.com/junxit/mail-archive/issues/387) | TUI: attach a new vault before the thread view reads its conversation again, and run the TUI's tests under eager tasks | [#165](https://github.com/junxit/mail-archive/issues/165), [#270](https://github.com/junxit/mail-archive/issues/270) | nothing yet | Stale once per vault, until the next refresh |
| [#458](https://github.com/junxit/mail-archive/issues/458) | TUI: open the mail when cache.db's checkpoint thread can't start, and checkpoint as before when it stops | [#439](https://github.com/junxit/mail-archive/issues/439) | nothing yet | Only a checkpoint thread that can't start or stops early (review: Lows) |
| [#425](https://github.com/junxit/mail-archive/issues/425) | TUI: keep a flag change the list shows, and a read mark that waits, when the list is read again | [#9](https://github.com/junxit/mail-archive/issues/9), [#386](https://github.com/junxit/mail-archive/issues/386) | nothing yet | The list's look only; nothing wrong reaches the server |
| [#440](https://github.com/junxit/mail-archive/issues/440) | Reader: keep a read mark that waits for the vault through s, as one owed while a write runs is kept | [#386](https://github.com/junxit/mail-archive/issues/386), [#407](https://github.com/junxit/mail-archive/issues/407) | nothing yet | Only `s` pressed while a read mark waits for the vault; opening the message again marks it read |
| [#454](https://github.com/junxit/mail-archive/issues/454) | Reader: have U's take-back of a read mark ask the server when the header cache has the message unread | [#386](https://github.com/junxit/mail-archive/issues/386), [#407](https://github.com/junxit/mail-archive/issues/407) | nothing yet | Only another client's read that no sync has brought in yet (review: Low) |
| [#430](https://github.com/junxit/mail-archive/issues/430) | Sync: owe each flag change's vault rename as the change is written, so Ctrl-C, a crash or a kill drops none | [#420](https://github.com/junxit/mail-archive/issues/420) | nothing yet | Only a sync cut short by Ctrl-C, a crash or a kill (review: Low) |
| [#431](https://github.com/junxit/mail-archive/issues/431) | Vault: make a rename owed before a message left its folder, to the flags it had there | [#420](https://github.com/junxit/mail-archive/issues/420) | nothing yet | Waits for the owner's answer on D2; not a regression (review: Low) |
| [#432](https://github.com/junxit/mail-archive/issues/432) | Live updates: stop a watcher's owed renames as the app quits or a sweep waits, and leave the rest owed | [#400](https://github.com/junxit/mail-archive/issues/400), [#420](https://github.com/junxit/mail-archive/issues/420) | nothing yet | Only a big backlog of owed renames, which a quit waits for (review: Low) |
| [#433](https://github.com/junxit/mail-archive/issues/433) | Doctor: find vault files whose names don't match their messages' flags, as after cache.db is deleted | [#420](https://github.com/junxit/mail-archive/issues/420) | nothing yet | Waits for the owner's answer; only names out of step, as after `cache.db` is deleted |
| [#448](https://github.com/junxit/mail-archive/issues/448) | Export and import: refuse an export into the vault, and an import of the vault's own files by any path to them | [#17](https://github.com/junxit/mail-archive/issues/17) | nothing yet | Only an export into the vault, or the vault imported by another path to it; nothing is lost (review: Lows) |
| [#449](https://github.com/junxit/mail-archive/issues/449) | TUI: list imported mail under its source, open it in the reader and find it in search | [#17](https://github.com/junxit/mail-archive/issues/17) | nothing yet | Imported mail is in the vault, with its records, only not shown; nothing is lost |
| [#450](https://github.com/junxit/mail-archive/issues/450) | Vault: have doctor check imported mail and rebuild-index record it again, and refuse a vault that lost vault.db while holding it | [#4](https://github.com/junxit/mail-archive/issues/4), [#17](https://github.com/junxit/mail-archive/issues/17) | nothing yet | Only an imported file changed or gone, or a lost `vault.db`; the files stay (review: Low) |

## Dependency graph

```mermaid
flowchart LR
    subgraph Phase1["Phase 1: Read-only vault"]
        T1["1. Config, credentials, logging"]
        T2["2. IMAP protocol and fake server"]
        T27["27. Mail generator"]
        T45["45. Bidi character check"]
        T28["28. IMAP adapter and Dovecot"]
        T3["3. Sync engine"]
        T44["44. Network I/O ban"]
        T46["46. Non-ASCII passwords"]
        T47["47. Dovecot image updates"]
        T4["4. .eml vault and archive"]
        T55["55. Login fixes"]
        T56["56. Unreadable headers"]
        T57["57. One-line fields"]
        T5["5. Demo mailbox"]
        T6["6. State and search"]
        T62["62. Hardening"]
        T68["68. First Message-ID"]
        T71["71. Login CAPABILITY reply"]
        T7["7. TUI panes and keys"]
        T29["29. TUI actions"]
        T30["30. TUI settings and themes"]
        T8["8. Reader"]
    end
    subgraph Phase2["Phase 2: Everyday client"]
        T65["65. Retry minimal rows"]
        T66["66. Unmounted drive check"]
        T78["78. Link renumbered or moved mail by its bytes"]
        T89["89. Demo skips the mount check"]
        T90["90. No second file for mail in the vault"]
        T91["91. Remember the scope"]
        T92["92. Retired accounts in the sidebar"]
        T93["93. Exit when the terminal goes away"]
        T94["94. Index vault files at TUI start"]
        T113["113. Index opened mail without vault.db's lock"]
        T127["127. Steady search bench"]
        T131["131. Retry a failed start-up index"]
        T137["137. No spin without a terminal"]
        T198["198. Settings placed by tomlkit's public API"]
        T216["216. Config edits keep CRLF line endings"]
        T288["288. A blank line before an added account"]
        T33["33. Vault bin"]
        T9["9. Server writes"]
        T124["124. Archives skip mail removed from the vault"]
        T128["128. Vault bin view"]
        T129["129. Remove a selection or a conversation"]
        T130["130. Bin entries after vault.db is lost"]
        T147["147. Finish a cut-short purge or removal"]
        T148["148. Flush the bin's restores and recoveries"]
        T149["149. An entry that can't be looked at"]
        T150["150. Twins compared by hash"]
        T176["176. Gmail label stores checked"]
        T177["177. No write to every UID"]
        T178["178. A wider read-only tripwire"]
        T233["233. No moves out of All Mail to a label"]
        T203["203. Flag changes checked by an owed reply"]
        T231["231. Big moves and deletes in linear time"]
        T232["232. Gmail labels with spaces and accents"]
        T265["265. Sweeps keep a later write's dirty mark"]
        T306["306. HIGHESTMODSEQ never moved past others' changes"]
        T311["311. Whether a fetch confirms Gmail label moves"]
        T339["339. A big delete's bin copies kept in batches"]
        T234["234. Writable sessions refused at run time"]
        T235["235. Built names caught by both tripwires"]
        T321["321. Built-ins and getmembers caught by the scans"]
        T180["180. Cut-short purges written down"]
        T201["201. The bin's deletes flushed first"]
        T215["215. Restores past rewritten twins, no FIFO waits"]
        T218["218. Doctor carries on past what it can't read"]
        T220["220. Removals whose server copy moved to Trash"]
        T226["226. A running bin job said before asking"]
        T284["284. Words for a purge whose flush failed"]
        T309["309. No FIFO waits at the marker, one read per file"]
        T313["313. Empty-bin words found past a wrapped path"]
        T10["10. Conversations"]
        T11["11. Explorer"]
        T12["12. Unified inbox and views"]
        T132["132. Reopen All Inboxes or a view"]
        T135["135. View names unique beyond ASCII"]
        T217["217. No invisible characters in view names"]
        T225["225. Esc gives back what was under a view"]
        T13["13. Live updates"]
        T112["112. Refused logins, watchers' threads"]
        T125["125. No login to open mail after a refusal"]
        T126["126. Watch again once the password is back"]
        T151["151. No archive login after a refusal"]
        T152["152. One password read while refused"]
        T153["153. Our own refusals said as ours"]
        T154["154. A note while a server is unavailable"]
        T155["155. The reader opens again after a refusal"]
        T156["156. One login in flight per account"]
        T221["221. A password wait shown, ended by any login"]
        T236["236. One password read while it fails"]
        T238["238. Writes log in as every other login does"]
        T239["239. Stopped watchers stop waiting at once"]
        T266["266. The reader opens again with the password back"]
        T270["270. One fetch per message through a re-read"]
        T271["271. Logins never sent said as ours"]
        T272["272. Whether the reader names ctrl+r"]
        T318["318. Mark read once on opening, so U sticks"]
        T320["320. Login turns taken before the vault's lock"]
        T326["326. Watchers retry on their own when unavailable"]
        T346["346. Password read again after a refusal it waited for"]
        T386["386. Read marks kept while the vault is busy"]
        T404["404. No read marks set off by a re-read"]
        T407["407. Read marks owed through another write"]
        T400["400. Watchers' syncs rename vault files"]
        T420["420. Renames a busy vault turned away made later"]
        T34["34. Server auto-detection"]
        T103["103. Vault copies in their threads"]
        T114["114. Long threads' cards made lazily"]
        T115["115. Shorter collection pauses"]
        T116["116. Retired accounts' search and threads"]
        T223["223. A retired account's address as me"]
        T224["224. Retired accounts' copies threaded alike"]
        T289["289. Search results gathered into conversations"]
        T359["359. The cursor kept on an expanded conversation"]
        T133["133. Bounded j and k steps, kept folds"]
        T134["134. Whole-conversation scroll bar"]
        T222["222. Home and End in one move"]
        T281["281. Home and End make a message current"]
        T287["287. j steps find a card from the one above"]
        T315["315. Body widgets reused by kind"]
        T398["398. Muted text in the theme's muted color"]
        T423["423. Cursor and selected rows in their own shades"]
        T136["136. Minimal rows threaded by their header"]
        T242["242. Gmail and older minimal rows threaded"]
        T157["157. Gmail vault copies by X-GM-THRID"]
        T158["158. The command line's search threads"]
        T159["159. Vault-only replies end needs-reply"]
        T160["160. A row's thread worked out once"]
        T230["230. List benches for Gmail and a new cache.db"]
        T371["371. A 30-minute bench job"]
        T409["409. Test job shards, slowest tests, a time limit"]
        T161["161. Explorer pages a big level"]
        T162["162. Explorer's wide date spans"]
        T163["163. Explorer browses views"]
        T204["204. Pages kept off a reloaded level"]
        T227["227. Fewer lookups for Explorer's in-vault counts"]
        T282["282. Mail at the calendar's edges in date groups"]
        T347["347. Month and day groups counted by their own dates"]
        T374["374. 9999-12-31 starts at local midnight"]
        T164["164. Fewer widgets per card"]
        T202["202. A relative bound on j and k steps"]
        T165["165. Steadier tests under load"]
        T166["166. Benches for the locks held"]
        T167["167. No password in imaplib's log"]
        T179["179. Handlers safe at start and quit"]
        T181["181. Six claims made true"]
        T237["237. Cancelled bin reads and saves end quietly"]
        T240["240. A relative GC bound, mended timeouts"]
        T241["241. Shorter lock holds for opened mail"]
        T245["245. Steadier signal and load tests"]
        T273["273. A drag median bound, a recalibrated reference"]
        T274["274. The GC bench's walks bounded, with timeouts"]
        T276["276. Workers handed functions, not coroutines"]
        T411["411. Steadier theme, End, snapshot and bench tests"]
        T439["439. Steadier lock, thumb-move and j/k step bounds"]
    end
    subgraph Phase3["Phase 3: Clear the server safely"]
        T14["14. Archive and delete engine"]
        T15["15. Bulk operations UI"]
        T16["16. Backup mirror"]
        T17["17. Export and import"]
        T31["31. Restore, archive everything"]
    end
    subgraph Phase4["Phase 4: Compose"]
        T18["18. SMTP and outbox"]
        T107["107. SMTP auto-detection"]
        T19["19. Compose"]
        T20["20. Drafts"]
    end
    subgraph Phase5["Phase 5: Optional extras"]
        T21["21. Link and sender safety"]
        T22["22. Chat view"]
        T23["23. Insights"]
        T24["24. Contacts"]
        T32["32. Tags and Auto Tags"]
        T25["25. Background service"]
        T26["26. OAuth2"]
        T104["104. Subject fallback setting"]
    end
    subgraph Later["Later: gates no phase"]
        T219["219. An archive's failed indexing retried"]
        T345["345. Layout kept when a table splits the accounts"]
        T268["268. No label stored that a message has already"]
        T308["308. No MODSEQ owed where a folder keeps none"]
        T355["355. Empty labels refused before anything is sent"]
        T357["357. A refused label move takes back its stores"]
        T455["455. Label moves fetch labels before their stores"]
        T383["383. A sweep soon after a move or a delete"]
        T402["402. CHANGEDSINCE never puts back a write's flags"]
        T427["427. A bin copy whose level is too long left out"]
        T451["451. Gmail deletes for good where opted in"]
        T453["453. Plain deletes expunge where opted in"]
        T267["267. Writable sessions refused in the reader too"]
        T405["405. More routes to the built-ins caught"]
        T283["283. Link and attachment dialogs fit 80x24"]
        T305["305. Removals stop once a kept twin is gone"]
        T307["307. Mail linked only to a file with its bytes"]
        T452["452. On-disk checks read the disk on macOS"]
        T316["316. R's keys line, a long removal's progress"]
        T322["322. Held-back entries named once"]
        T324["324. Several-file removals recorded first"]
        T343["343. Why a restore refuses an unsettled entry"]
        T372["372. Finished purges named even when a command fails"]
        T373["373. A plain delete names the purges it finished"]
        T375["375. A marker that isn't a file refused at every look"]
        T376["376. Moved files checked before the move is recorded"]
        T401["401. Older bin records written in batches"]
        T403["403. Restores over a row a backup marked missing"]
        T228["228. Sender levels counted once, reloads bounded"]
        T229["229. Explorer keeps the cursor's message"]
        T317["317. A view's conversations read a page at a time"]
        T351["351. Fewer in-vault lookups for the header and search"]
        T399["399. A view's date groups sought by their own ranges"]
        T424["424. Archive takes 0001-01-01 and 9999-12-31"]
        T285["285. Explorer works a thread out once per row"]
        T379["379. Server rows' labels tested first, versions printed"]
        T426["426. Shard timings from several runs, -W error"]
        T428["428. The twelve slowest tests made quicker"]
        T459["459. Shard timings made again, unlisted files named"]
        T312["312. No sync advised for a retired account"]
        T340["340. A bench for the search page of 400 hits"]
        T344["344. Search takes a retired account's id"]
        T348["348. Every retired record in the TUI's search"]
        T354["354. What an archive filled in, said in the TUI"]
        T382["382. Expanded conversations kept through flags and moves"]
        T358["358. End keeps its message in view as bodies arrive"]
        T377["377. Steps from a card out of view without a full layout"]
        T378["378. Textual workarounds dropped once fixed upstream"]
        T244["244. Minimal rows dated by their Date"]
        T319["319. Views listed in scope, past 400 hits"]
        T352["352. Subdivision flags allowed in view names"]
        T456["456. Selected rows and sidebar cursors shaded apart"]
        T275["275. A relative bound on Explorer's year level"]
        T277["277. Kept notes in every test, drawn as settled"]
        T279["279. Attachments saved whole or not at all"]
        T310["310. Short worker descriptions, coroutines refused"]
        T353["353. Three more claims made true"]
        T356["356. Untimed Textual or Rich releases fail the suite"]
        T406["406. A plan's fill-in kept off opened mail"]
        T408["408. The runner's CPU named, a lower GC SHARE"]
        T457["457. STALLED re-checked, plan commits bounded"]
        T323["323. Unavailable servers not said to refuse"]
        T328["328. Password waits ended by any login, a write's too"]
        T342["342. Logins stopped as the app ends"]
        T350["350. The reader opens again on an add or a sweep's end"]
        T384["384. Sweeps' unavailable logins put off the watcher"]
        T385["385. Addresses checked as usernames are"]
        T410["410. Archives leave out only an unreadable password"]
        T387["387. A new vault attached first, tests under eager tasks"]
        T458["458. Mail opens when the checkpoint thread can't"]
        T425["425. Shown flags and waiting read marks kept on re-reads"]
        T440["440. Waiting read marks kept through s"]
        T454["454. U's take-back of a read mark asks the server"]
        T430["430. Renames owed as flag changes are written"]
        T431["431. Owed renames made after a message leaves"]
        T432["432. Watchers' owed renames stop for a quit or a sweep"]
        T433["433. Doctor finds names out of step with flags"]
        T448["448. Exports into the vault and imports of it refused"]
        T449["449. Imported mail listed, opened and searched"]
        T450["450. Doctor and rebuild-index read imported mail"]
    end
    T1 --> T3
    T2 --> T3
    T28 --> T3
    T3 --> T4
    T4 --> T5
    T27 --> T5
    T4 --> T6
    T27 --> T6
    T6 --> T78
    T4 --> T66
    T4 --> T68
    T5 --> T89
    T66 --> T89
    T78 --> T90
    T5 --> T7
    T6 --> T7
    T7 --> T8
    T8 --> T9
    T29 --> T9
    T33 --> T9
    T8 --> T10
    T10 --> T11
    T10 --> T12
    T10 --> T103
    T10 --> T104
    T10 --> T114
    T10 --> T115
    T10 --> T116
    T92 --> T116
    T114 --> T133
    T114 --> T134
    T133 --> T202
    T134 --> T222
    T222 --> T281
    T222 --> T287
    T10 --> T136
    T65 --> T136
    T136 --> T242
    T136 --> T244
    T242 --> T244
    T12 --> T132
    T12 --> T135
    T135 --> T217
    T132 --> T225
    T12 --> T319
    T163 --> T319
    T217 --> T352
    T11 --> T161
    T11 --> T162
    T11 --> T163
    T12 --> T163
    T161 --> T204
    T161 --> T227
    T161 --> T228
    T11 --> T229
    T162 --> T282
    T161 --> T317
    T163 --> T317
    T162 --> T347
    T227 --> T347
    T227 --> T351
    T282 --> T374
    T374 --> T424
    T163 --> T399
    T347 --> T399
    T10 --> T157
    T103 --> T157
    T6 --> T158
    T103 --> T158
    T6 --> T159
    T103 --> T159
    T10 --> T160
    T103 --> T160
    T103 --> T230
    T160 --> T230
    T160 --> T285
    T161 --> T285
    T230 --> T371
    T230 --> T379
    T371 --> T409
    T409 --> T426
    T409 --> T428
    T426 --> T459
    T116 --> T223
    T159 --> T223
    T116 --> T224
    T158 --> T224
    T158 --> T289
    T116 --> T312
    T224 --> T312
    T158 --> T340
    T289 --> T340
    T116 --> T344
    T116 --> T348
    T223 --> T348
    T116 --> T354
    T157 --> T354
    T10 --> T359
    T289 --> T359
    T359 --> T382
    T114 --> T164
    T115 --> T164
    T164 --> T315
    T222 --> T315
    T164 --> T398
    T315 --> T398
    T398 --> T423
    T423 --> T456
    T222 --> T358
    T281 --> T358
    T222 --> T377
    T287 --> T377
    T222 --> T378
    T287 --> T378
    T29 --> T13
    T13 --> T112
    T112 --> T125
    T112 --> T126
    T13 --> T151
    T112 --> T151
    T112 --> T152
    T125 --> T152
    T112 --> T153
    T112 --> T154
    T125 --> T155
    T112 --> T156
    T125 --> T156
    T126 --> T221
    T126 --> T236
    T152 --> T236
    T9 --> T238
    T156 --> T238
    T167 --> T238
    T178 --> T238
    T126 --> T239
    T156 --> T239
    T155 --> T266
    T236 --> T266
    T155 --> T270
    T165 --> T270
    T153 --> T271
    T155 --> T271
    T236 --> T272
    T9 --> T318
    T238 --> T318
    T156 --> T320
    T238 --> T320
    T154 --> T323
    T112 --> T326
    T154 --> T326
    T221 --> T328
    T238 --> T328
    T156 --> T342
    T239 --> T342
    T152 --> T346
    T239 --> T346
    T266 --> T350
    T154 --> T384
    T326 --> T384
    T271 --> T385
    T326 --> T385
    T320 --> T410
    T346 --> T410
    T9 --> T386
    T320 --> T386
    T9 --> T425
    T386 --> T425
    T12 --> T404
    T318 --> T404
    T266 --> T407
    T318 --> T407
    T386 --> T440
    T407 --> T440
    T386 --> T454
    T407 --> T454
    T9 --> T400
    T13 --> T400
    T306 --> T400
    T400 --> T420
    T420 --> T430
    T420 --> T431
    T400 --> T432
    T420 --> T432
    T420 --> T433
    T165 --> T387
    T270 --> T387
    T9 --> T14
    T9 --> T176
    T9 --> T177
    T9 --> T178
    T9 --> T203
    T176 --> T233
    T9 --> T231
    T176 --> T231
    T176 --> T232
    T9 --> T265
    T233 --> T265
    T176 --> T268
    T233 --> T268
    T176 --> T306
    T203 --> T306
    T203 --> T308
    T306 --> T402
    T176 --> T311
    T203 --> T311
    T9 --> T339
    T33 --> T339
    T231 --> T339
    T33 --> T427
    T339 --> T427
    T232 --> T355
    T232 --> T357
    T268 --> T455
    T311 --> T455
    T265 --> T383
    T178 --> T234
    T178 --> T235
    T234 --> T267
    T235 --> T321
    T321 --> T405
    T14 --> T15
    T15 --> T16
    T12 --> T17
    T17 --> T448
    T17 --> T449
    T4 --> T450
    T17 --> T450
    T14 --> T451
    T14 --> T452
    T9 --> T453
    T14 --> T453
    T9 --> T18
    T10 --> T19
    T18 --> T19
    T19 --> T20
    T33 --> T20
    T8 --> T21
    T10 --> T22
    T12 --> T23
    T19 --> T24
    T13 --> T25
    T18 --> T26
    T2 --> T28
    T7 --> T29
    T7 --> T30
    T7 --> T91
    T7 --> T92
    T7 --> T93
    T6 --> T94
    T7 --> T94
    T8 --> T113
    T6 --> T127
    T94 --> T131
    T131 --> T219
    T93 --> T137
    T14 --> T31
    T12 --> T32
    T8 --> T33
    T33 --> T124
    T33 --> T128
    T33 --> T129
    T33 --> T130
    T33 --> T147
    T33 --> T148
    T33 --> T149
    T33 --> T150
    T9 --> T180
    T147 --> T180
    T148 --> T201
    T149 --> T201
    T148 --> T215
    T150 --> T215
    T147 --> T218
    T149 --> T218
    T33 --> T220
    T128 --> T226
    T8 --> T283
    T226 --> T283
    T180 --> T284
    T201 --> T284
    T218 --> T284
    T129 --> T305
    T150 --> T305
    T220 --> T305
    T90 --> T307
    T215 --> T307
    T215 --> T309
    T128 --> T313
    T129 --> T316
    T180 --> T322
    T129 --> T324
    T147 --> T324
    T149 --> T343
    T218 --> T343
    T284 --> T372
    T284 --> T373
    T309 --> T375
    T309 --> T376
    T130 --> T401
    T130 --> T403
    T30 --> T34
    T30 --> T198
    T198 --> T216
    T216 --> T288
    T288 --> T345
    T18 --> T107
    T34 --> T107
    T28 --> T44
    T28 --> T46
    T28 --> T47
    T46 --> T55
    T55 --> T71
    T3 --> T56
    T3 --> T57
    T56 --> T62
    T57 --> T62
    T62 --> T71
    T56 --> T65
    T56 --> T68
    T8 --> T165
    T10 --> T165
    T113 --> T166
    T115 --> T166
    T46 --> T167
    T55 --> T167
    T7 --> T179
    T165 --> T179
    T11 --> T181
    T124 --> T181
    T128 --> T181
    T179 --> T237
    T165 --> T240
    T166 --> T240
    T202 --> T240
    T166 --> T241
    T241 --> T406
    T5 --> T245
    T165 --> T245
    T134 --> T273
    T202 --> T273
    T202 --> T274
    T240 --> T274
    T161 --> T275
    T162 --> T275
    T202 --> T275
    T245 --> T276
    T245 --> T277
    T8 --> T279
    T237 --> T279
    T276 --> T310
    T181 --> T353
    T273 --> T356
    T273 --> T408
    T274 --> T408
    T30 --> T411
    T222 --> T411
    T241 --> T439
    T411 --> T439
    T439 --> T457
    T439 --> T458
```

## Order of work

Ticket numbers don't follow build order, because some tickets were split after review. The
tables above, and the steps below, do.

**Phase 1** is mostly a chain:

1. #1, #2 and #27, in parallel.
2. #28, once #2 is merged.
3. #3, #44, #46 and #47, in parallel.
4. #4, #55, #56 and #57, in parallel.
5. #5, #6, #62 and #68, in parallel.
6. #7.
7. #29, #30 and #8, in parallel.

#45, the check for bidirectional control characters, builds only on Phase 0, so it can run at
any time.

#71, which stops reporting a CAPABILITY reply that can't be read after the login as a refused
login, builds on #55 and #62, so it can start once #62 is merged.

**After Phase 1,** these lanes can run in parallel. A ticket marked (Later) is in
[Later](#later): it gates no phase, and waits until the owner schedules it.

| Lane | Order |
|---|---|
| Server writes and safe deletion | #33 → #9 (also needs #29) → #14 → #15 → #16; #14 → #31; #451 (Later) and #452 (Later) after #14, and #453 (Later) after #9 and #14 |
| Server writes' follow-ups | #9 → #176, #177 and #178; #176 → #233 → #203 → #231 → #232, one at a time; #178 → #234 and #235; #267 (Later) after #234, and #321 after #235; #405 (Later) after #321; #265 after #9 and #233, and #268 (Later) after #176 and #233; #383 (Later) after #265; #306 after #176 and #203, and #308 (Later) after #203; #402 (Later) after #306; #311 after #176 and #203, its question answered by the owner on 2026-12-11 (a fetch confirms a Gmail label move), with #268 (Later) folded into its Scope: #268 closes when #311's pull request merges; #455 (Later) after #268 and #311; #318 after #9 and #238, and #386 after #9 and #320; #404 after #12 and #318, and #407 after #266 and #318, which land after #386, as one group (below); #425 (Later) after #9 and #386, and #440 (Later) and #454 (Later) after #386 and #407; #339 after #9, #33 and #231, and #427 (Later) after #33 and #339; #355 (Later) and #357 (Later) after #232, though work on #357 waits for the owner's Gmail check of #232; #373 (Later) after #284 |
| The vault bin's follow-ups | #33 → #124, #128, #129, #130, #147, #148, #149, #150 and #220; #180 after #147 and #9; #201 after #148 and #149; #215 after #148 and #150; #218 after #147 and #149; #226 after #128; #284 after #180, #201 and #218; #129 → #305 (Later; also needs #150 and #220), #316 (Later) and #324 (Later; also needs #147); #215 → #307 (Later; also needs #90) and #309; #313 after #128, and #322 (Later) after #180; #343 (Later) after #149 and #218; #372 (Later) after #284, and #375 (Later) and #376 (Later) after #309; #401 (Later) and #403 (Later) after #130 |
| Compose | #9 → #18 → #19 (also needs #10) → #20 (also needs #33) |
| Conversations and views | #10 → #11, #12, #103, #114, #115, #116 (also needs #92) and #136 (also needs #65); #114 → #133 → #134, both after #115; #222 after #134, and #281 and #287 after #222; #358 (Later) after #222 and #281; #377 (Later) and #378 (Later) after #222 and #287, though work on #378 waits for a Textual release that fixes the full layouts the app works around; #202 after #133; #164 after #114 and #115, and #315 after #164 and #222; #398 after #164 and #315, #423 after #398, and #456 (Later) after #423; #103 → #157 and #160 (also needing #10), and #158 and #159 (also needing #6); #230 after #103 and #160, and #379 (Later) after #230; #223 after #116 and #159, and #224 after #116 and #158; #289 after #158; #340 (Later) after #158 and #289, though its bound is the owner's to choose at its pull request; #359 after #10 and #289, and #382 (Later) after #359; #312 (Later) after #116 and #224; #344 (Later) after #116, #348 (Later) after #116 and #223, and #354 (Later) after #116 and #157; #136 → #242 → #244 (Later); #12 → #17, #23, #32, #132 and #135; #448 (Later) and #449 (Later) after #17, and #450 (Later) after #4 and #17; #217 after #135, and #225 after #132; #352 (Later) after #217; #319 (Later) after #12 and #163; #387 (Later) after #165 and #270 |
| Explorer's follow-ups | #11 → #161, #162 and #229 (Later); #204, #227 and #228 (Later) after #161; #163 after #11 and #12; #282 after #162, and #285 (Later) after #160 and #161; #317 (Later) after #161 and #163; #347 after #162 and #227, and #351 (Later) after #227; #374 after #282, and #424 (Later) after #374; #399 (Later) after #163 and #347 |
| Live updates and logins | #13 (after #29) → #25 and #112; #112 → #125, #126, #153, #154 and #151 (also needs #13); #125 → #155, and #152 and #156 (also needing #112); #126 → #221, #236 (also needs #152) and #239 (also needs #156); #238 after #9, #156, #167 and #178; #155 → #266 (also needs #236), #270 (also needs #165) and #271 (also needs #153); #272 after #236; #154 → #323 (Later) and #326 (also needs #112); #238 → #320 (also needs #156) and #328 (Later; also needs #221); #239 → #342 (Later; also needs #156) and #346 (also needs #152); #350 (Later) after #266; #326 → #384 (Later; also needs #154) and #385 (Later; also needs #271); #400 (after #9, #13 and #306) → #420 → #430 (Later), #431 (Later), #432 (Later; also needs #400) and #433 (Later); #410 (Later) after #320 and #346 |
| Account setup | #34, after #30 → #107 (also needs #18) |
| Extras that need only Phase 1 or #10 | #21 after #8, #22 and #104 after #10 |
| The rest of Phase 5 | #24 after #19, #26 after #18 |

#65, which fetches a minimal row's headers again, builds only on #56, so it can start once #56 is
merged, before Phase 1 is done.

#66, which refuses to make a vault under an unmounted drive, builds only on #4, so it can start
once #4 is merged, before Phase 1 is done.

#78, which matches archived mail to its server copy by its bytes after each sweep, for mail
without a Message-ID once the server renumbers its folder or another client moves it, and for
any mail on a server that reports new sizes when it renumbers a folder, builds only on #6, so it
can start once #6 is merged, before Phase 1 is done.

#89, which lets the demo's own vault skip the mount check, builds on #5 and #66, so it can start
once both are merged, before Phase 1 is done.

#90, which writes no second file for mail whose bytes the account's vault already holds, builds
only on #78, so it can start once #78 is merged, before Phase 1 is done. If its design changes
D2's per-folder layout, building waits until the owner approves that change to decisions.md.

#91, #92 and #93, which remember the scope switch, list retired accounts' archived mail, and exit
when the terminal goes away without a hangup, build only on #7, so each can start once #7 is
merged, before Phase 1 is done. #94, which indexes the vault files that aren't indexed yet when
the TUI starts, so that every vault copy shows its sender and subject, builds on #6 and #7, so it
can start once both are merged, before Phase 1 is done.

#113, which indexes an opened message for search without taking `vault.db`'s write lock, builds
only on #8, so it can start once #8 is merged, before Phase 1 is done.

#127, which steadies the search bench's slowest query on CI's runners, builds only on #6; #131,
which tries a failed start-up index again within the session, only on #94; and #137, which keeps
the TUI from spinning on a standard input that isn't a terminal, only on #93. So each can start
once that one ticket is merged.

#165, which steadies the three tests that fail only under load, builds on #8 and #10; #166, which
benches how long indexing and syncing hold their locks, on #113 and #115; and #167, which checks
that `AUTHENTICATE PLAIN` leaves no password in imaplib's record, on #46 and #55, both Phase 1,
so it can start at once.

#179, which keeps the app's handlers from failing while it composes and as it quits, builds on
#7 and #165; and #181, which corrects six claims that later changes made untrue, on #11, #124
and #128. So each can start once those are merged.

#353 (Later), which corrects three more claims, on retired folders, removed mail and a Gmail
archive's count, builds only on #181, so it can start once #181 is merged.

#198, which places a new setting of the look in the config file with tomlkit's public API only,
builds only on #30, part of Phase 1, so it can start at once.

#216, which ends each line a config edit adds as the file's own lines end, so that a file with
CRLF line endings keeps them, builds only on #198, so it can start once #198 is merged.

#288, which leaves a blank line before an account that `account add` adds after a last line with
no line break, builds only on #216, so it can start once #216 is merged.

#345 (Later), which has a config edit keep the layout of a file whose accounts another table splits,
such as `[keys]` between two accounts, builds only on #288, so it can start once #288 is merged.

#219 (Later), which tries the indexing again after an archive's own indexing fails, or one fails in
a way the job doesn't expect, builds only on #131; and #237, which has the vault bin's read, an
attachment's save and a view's save end quietly when a quit cancels them, only on #179. So each can
start once that one ticket is merged.

#279 (Later), which saves an attachment whole or not at all, even while the run ends, builds on #8
and #237; and #283 (Later), which fits the link list and the attachment dialog at 80x24 and says one
older bin entry in the singular, on #8 and #226. #8 is part of Phase 1, so #279 can start once #237
is merged, and #283 once #226 is.

#240, which bounds the GC bench's collections relative to its runner and mends `run_apart()`'s
timeouts, builds on #165, #166 and #202; #241, which keeps a big archive plan and a sync's
threading from holding up opened mail, on #166; and #245, which steadies the demo's signal test
and the tests that fail under load, on #165 and #5. So each can start once those are merged.

#406 (Later), which keeps an archive plan's fill-in and roll-forward from holding up opened mail,
builds only on #241, which is merged, so it can start once the owner schedules it.

#458 (Later), which has the TUI open the mail when `cache.db`'s checkpoint thread can't start, and
checkpoint as before when that thread stops, builds only on #439, which is merged, so it can start
once the owner schedules it.

#273, which lets one slow move pass the drag bench, bounds its median move and recalibrates the
reference the thread benches' bounds scale by, builds on #134 and #202; #274, which bounds the
objects the GC bench's collections walk, times the reference beside them and gives the bench's
processes timeouts, on #202 and #240; and #275 (Later), which bounds Explorer's year level relative
to its runner, on #161, #162 and #202. So each can start once those are merged.

#356 (Later), which fails the fast suite on a Textual or Rich release the benches' reference wasn't
timed with, builds only on #273, so it can start once #273 is merged.

#408 (Later), which has the benches name the runner's CPU beside the versions they print, and sets
the GC bench's `SHARE` below what a lost freeze reads, builds on #273 and #274, both merged, so it
can start once the owner schedules it.

#457 (Later), which re-checks the lock bench's `STALLED` share on more runners with a slow disk,
bounds the plan's own commits, and has the thread benches see a slowness of the first pass only,
builds only on #439, which is merged. Work on it waits until CI's bench job has met at least three
more runners with a slow disk since #442 merged (`f27f442`), as the lock bench's line shows them:
the plan's commits 50 ms or more at the longest; then it can start once the owner schedules it.

#371, which gives CI's bench job a 30-minute limit rather than 20, builds only on #230, which is
merged, so it can start at once.

#409, which splits CI's test job into parallel shards, lists its slowest tests and limits its time,
builds only on #371, which is merged, so it can start at once.

#426 (Later), which builds the timings of CI's test shards from several runs, runs the shards with
`-W error`, and keeps only failed tests' temporary directories, builds only on #409, which is
merged; the owner scheduled it on 2026-12-11, so it can start at once.

#428 (Later), which makes the fast suite's twelve slowest tests quicker without checking less,
builds only on #409, which is merged, so it can start once the owner schedules it.

#459 (Later), which makes the shards' timings again for the test files added since #426, and has
`--shard` name the files the table doesn't list, builds only on #426, which is merged, so it can
start once the owner schedules it. It lands after #428 (below), and is best made once #444, which
adds three test files, has merged.

#276, which hands each of the TUI's workers a function, never a coroutine object, and #277 (Later),
which has the TUI's tests read every notification through `said()` and checks that `drawn()` keeps
`MailArchiveApp.settled`'s conditions, build only on #245, so each can start once #245 is merged.

#310 (Later), which keeps a worker's arguments out of its description and has `later()` refuse a
coroutine object, builds only on #276, so it can start once #276 is merged.

#411, which steadies the CI flakes in a picked theme's screenshot, `End`'s return in the reader,
the snapshots of the keys screen, an expanded conversation, the settings screen and a
conversation's cards in the light theme, and the lock and thumb-move benches, builds on #30, part
of Phase 1, and #222, which is merged, so it can start at once. It lands with #313 as one group
(below).

#439, which steadies the lock bench's indexing bound, and the thread benches' thumb-move and j/k
step bounds, on CI's runners, builds on #241 and #411, both merged, so it can start at once. The
owner split it out of #411 on 2026-12-11.

**Phases are milestones, not gates.** A ticket can start as soon as everything it builds on is
merged. A phase is done only when its manual checks (below) pass.

**Groups.** A pull request may close a small group of tickets that change the same code, where this
file names the group ([D13](decisions.md#d13-tickets-and-workflow)). Each group below lands as one
pull request, on its first ticket's branch, and each of its tickets keeps its own review at its
tier:
- **#313 and #411**, tier none, or light if #411's fix changes `src/`, on
  `feature/313-bin-screen-wrapped-path`. Both may change `tests/tui/helpers.py`: #313 how a test
  reads the screen's text, and #411 what `settle()` waits for.
- **#404 and #407**, a full-tier pair, on `feature/404-unread-search-read-marks`. Both change the
  read mark's paths in `tui/app.py`: `on_message_list_highlighted()`, `_open_message()` and
  `_mark_read_on_open()`. #404 keeps a read of the list again from marking read a message the user
  didn't come to, and #407 keeps a read mark owed while another write runs. The pair lands after
  #386, and #407 reconciles with #386's change.

**Running tickets in parallel:**
- Give each ticket, or each group, its own worktree or clone.
- Tickets that change the same screens are safer in sequence:
  - #29 and #30 both extend #7's app;
  - #11 and #12 both change the sidebar and the message list;
  - #56 and #57 both change what `mail-archive sync` prints;
  - #103 and #116 both change how the list gathers vault copies into conversations;
  - #103 and #136 both add threading headers that the header cache's rows lack;
  - #114, #115, #133, #134, #222 and #164 all change the thread view's cards, and are built in
    that order;
  - #164, #281, #287, #315, #358 (Later), #377 (Later) and #378 (Later) all change the thread view
    and `ReaderPane`, and so may #411, if its fix is the app's;
  - #124 and #129 both change what a removal from the vault does;
  - #129, #181, #220, #284, #305 (Later), #316 (Later), #324 (Later) and #372 (Later) all change
    `ConfirmRemoval`'s words, or the removal job or a purge's notes in `tui/removing.py`;
  - #128, #130 and #372 (Later) all change what the vault bin lists;
  - #180, #283 (Later), #284 and #372 (Later) all change what the bin screen and a purge say;
  - #283 (Later), #284, #313, #343 (Later) and #372 (Later) all change
    `tests/tui/test_bin_screen.py`;
  - #283 (Later), #423 and #456 (Later) all change the TUI's snapshots in `tests/tui/__snapshots__`,
    and #411 steadies four of their tests;
  - #130 and #218 both change what `doctor` says of the vault bin's strays;
  - #401 (Later), #433 (Later) and #450 (Later) all add to what `doctor` reports: #401 each bin
    entry a lost `vault.db` would lose, #433 each vault file whose name doesn't match its flags, and
    #450 each imported file out of step with its record;
  - #375 (Later) and #450 (Later) both change what refuses a vault: #375 a marker that isn't a
    regular file, wherever it is looked at, and #450 a lost `vault.db` while the vault holds
    imported mail;
  - #15, #18, #31, #449 (Later) and #450 (Later) all meet the vault's imported mail: #449 lists it
    and has #15's `B` and `D` refuse it, #450 has `doctor` and `rebuild-index` read it, #31 restores
    it to a server, and #18 writes its outbox beside it under `Local/`;
  - #448 (Later) and #449 (Later) both change `core/exchange.py`: #448 where an export may write
    and what an import may read, and #449 an export of imported mail;
  - #125 and #126 both change how live updates log in;
  - #126, #221, #234, #239, #326, #328 (Later), #342 (Later), #384 (Later), #400 and #432 (Later)
    all change `AccountWatcher`;
  - #384 (Later), #385 (Later), #400 and #430 (Later) all change `core/live.py`: its
    `AccountWatcher`, or its docstrings;
  - #323 (Later), #326 and #384 (Later) all change what follows a login its server fails only for
    now (`[UNAVAILABLE]`), and `tests/tui/test_live.py`'s stand-in;
  - #153, #154, #155, #221, #266, #271, #328 (Later), #350 (Later) and #384 (Later) all change what
    the status bar says of an account, or what a login that works sets off;
  - #383 (Later), #384 (Later), #400 and #432 (Later) all change `tui/live.py`: when `LiveUpdates`
    sweeps, what a sweep's login sets off, or what its watchers are handed;
  - #386, #400 and #420 all change who takes the vault's lock, and when: #386 a read mark the lock
    turned away, #400 a watcher's renames, and #420 the renames a busy vault turned away;
  - #420 changes the sync job's and the watcher's renames in `tui/syncing.py`, which #400 changes
    too, and the command line's in `cli.py`;
  - #375 (Later), #430 (Later) and #432 (Later) all change the owed renames in `tui/syncing.py`:
    #375 where `_owe()` and `_with_a_cache_of_its_own()` look at the vault's marker, #430 what the
    sync job and the watcher owe, and #432 the stop the watcher's renames are handed;
  - #238 and #271 both change what `Logins.problem()` says, or where it is said;
  - #271 and #323 (Later) both change the words of a failed login, and maybe the adapter's
    `_log_in()`;
  - #176 and #455 (Later) change `core/writes.py`'s moves, which #14's engine reuses, and #15
    through it;
  - #176 and #203 both change how `core/writes.py` reads what a store answers;
  - #231, #232 and #233 change `core/writes.py` with #176 and #203: after #176, #233 comes first,
    then #203, #231 and #232, one at a time;
  - #265, #268 (Later), #306, #308 (Later), #311, #339, #355 (Later), #357 (Later), #373 (Later),
    #402 (Later), #431 (Later), #453 (Later) and #455 (Later) change `core/writes.py` too, and land
    one at a time with #203, #231 and #232; #357 and #455 change the same loop, in `_relabel()`;
  - #306 changes `core/writes.py`'s `change_flags()`, which #308 (Later), #386 and #402 (Later) may
    change too, and #402 its `_changed_since()`;
  - #400, #402 (Later), #420 and #430 (Later) all change what follows a sync's read of flag changes:
    a vault file's name, the flags a row keeps, or the renames owed; #402 and #430 both change
    `core/sync.py`'s `_apply_flags()`;
  - #430 (Later), #431 (Later) and #433 (Later) all change how `cache.db`'s `owed_renames` is
    written or read: #430 owes each rename in the transaction that writes its flags, #431 makes
    those whose message has left its folder, and #433 has `doctor` find names out of step with
    their flags, and may have it owe them;
  - #268 (Later), which keeps a fetch-confirmed undo from taking off a label the message had, is
    folded into #311's Scope (the owner, 2026-12-11): #311's pull request does its work, and #268
    closes when it merges;
  - #306 is worth landing before #15, whose bulk writes widen the window it closes, though #15
    doesn't wait for it;
  - #339 is worth landing before #15, whose bulk Delete it keeps from holding the vault's lock for
    minutes, though #15 doesn't wait for it;
  - #451 (Later) and #453 (Later) both expunge mail where an account sets
    `server_delete = "expunge"`, with what #14 adds: #451 in archive & delete on Gmail, and #453 in
    a plain delete, as `#` makes it, and #15's Bulk Delete and #20's discarded drafts once they
    land; whichever of the two lands second carries the rule to a plain delete on Gmail, and
    #427 (Later) changes a plain delete's copies into the bin;
  - #307 (Later) and #452 (Later) both change how a vault file's bytes are read on the disk: #307
    before mail is linked to the file, and #452 in `sha256_on_disk()`, through which #14 checks a
    vault copy before the server's is deleted;
  - #238, #318, #320, #328 (Later), #373 (Later), #375 (Later), #383 (Later), #386, #407,
    #440 (Later), #453 (Later) and #454 (Later) all change the write jobs in `tui/writing.py`, and
    #440 and #454 the same one, `flags()`;
  - #178, #234, #235, #267 (Later), #320, #321 and #405 (Later) all change the read-only safety net
    in `tests/core/test_read_only_sessions.py`;
  - #147, #148, #149, #150, #180, #201, #215, #218, #284, #309, #322 (Later), #324 (Later), #339,
    #343 (Later), #372 (Later), #373 (Later), #376 (Later), #401 (Later), #403 (Later) and
    #427 (Later) all change `core/bin.py`: its recover and restore paths, its moves and copies into
    the bin, its purges, or its records;
  - #130 changes how `core/bin.py` records an entry, and how a purge takes it, which #309,
    #322 (Later), #339, #376 (Later), #401 (Later) and #403 (Later) change too;
  - #343 (Later) changes `core/bin.py`'s `restore()`, which #130, #372 (Later) and #403 (Later) may
    change too;
  - #157, #180, #223, #322 (Later), #324 (Later), #450 (Later) and #453 (Later) may each add a vault
    migration, which takes the next free number, so they land one at a time (#17's is 0015, and
    #14's 0016, open in #444, so the next is 0017);
  - #244 (Later), #265, #402 (Later), #420, #430 (Later) and #449 (Later) may each add a cache
    migration, which takes the next free number, so they land one at a time (#420's is 0014, so the
    next is 0015);
  - #151, #152, #156, #236, #238, #239, #320, #342 (Later) and #346 all change how a login is made;
  - #271, #342 (Later), #346 and #410 (Later) all change `RefusedLogins` in `core/logins.py`: its
    `log_in()` or its `refuses()`;
  - #219 (Later), #320, #323 (Later), #354 (Later) and #410 (Later) all change `tui/archiving.py`'s
    `_archive()`;
  - #241, #353 (Later) and #406 (Later) all change `core/jobs.py`'s `_start_archive()`, and
    #354 (Later) may change what it fills in, which #406 writes in smaller transactions;
  - #345 (Later) changes `config.py`'s `remove_account()`, which #354 (Later) may change too;
  - #345 (Later) and #385 (Later) both change `config.py` and `tests/test_config.py`;
  - #155, #179, #266, #270, #318, #350 (Later), #387 (Later), #404 and #407 all change how the app
    opens the reader's message;
  - #386, #404, #407 and #425 (Later) all change the read mark's paths in `tui/app.py`, and land in
    that order, #404 and #407 as one group; #440 (Later) changes them too, after #386 and #407:
    #425's Scope has `s` drop a read mark that waits, which #440 reverses, so whichever of #425 and
    #440 lands second carries the other's change over; #454 (Later) changes them too, after #386
    and #407, and README's read-mark bullet and `docs/PLAN.md` §5.7 and §6.1, which #440 changes
    too;
  - #375 (Later) changes `tui/data.py`'s `changed()`, which #387 (Later) may change too, and
    #458 (Later) the same file's `MailData.serve()` and its checkpoint thread;
  - #266, #267 (Later), #272, #323 (Later), #342 (Later) and #350 (Later) all change
    `Foreground._attempt()`, the reader's login, or what the reader says when it fails;
  - #279 (Later) and #283 (Later) both change saving an attachment: how it is written, and how its
    dialog fits;
  - #157, #158, #159, #160, #223, #224, #312 (Later), #348 (Later) and #354 (Later) all change how
    vault copies are threaded or searched;
  - #265 and #312 (Later) may both change `mail-archive search`'s notes, in `cli.py`'s `_search()`,
    which #344 (Later), #375 (Later) and #383 (Later) change too;
  - #289 gathers a search's and a view's hits into conversations, through reads that #157, #163,
    #224, #229 (Later), #319 (Later), #348 (Later), #351 (Later) and #449 (Later) change too;
  - #318, #319 (Later), #359, #382 (Later), #404, #425 (Later) and #449 (Later) all change how
    `MessageList` reads its rows again, or what its `_announce()` sets off;
  - #319 (Later), #382 (Later), #404, #407, #423, #449 (Later) and #456 (Later) all change
    `MessageList` in `tui/widgets/message_list.py`: the rows it lists, how it reads them again, or
    how it draws them;
  - #157, #241 and #242 all change how `core/conversations.py` threads;
  - #157, #230, #244 (Later) and #379 (Later) all change the list's statements, or what
    `is:needs-reply` reads;
  - #161, #228 (Later), #230, #275 (Later), #317 (Later), #347, #351 (Later) and #379 (Later) all
    change the list bench, and #230 is worth landing before #157, whose cost it measures, though
    #157 doesn't wait for it;
  - #227 and #275 (Later) both set the bound on Explorer's year level, `YEAR_LEVEL_TARGET`, and
    whichever lands second carries the other's change over;
  - #240, #241, #371 and #457 (Later) all change the lock bench, and #411 and #439 may;
    #406 (Later) is judged by its bounds, which #439 and #457 (Later) may move;
  - #273, #274 and #275 (Later) all change or use the benches' reference in
    `tests/bench/tooling.py`, and are built in that order;
  - #356 (Later) and #408 (Later) change `tests/bench/tooling.py` beside the reference too, and #439
    and #457 (Later) may; they land one at a time with #274 and #275 (Later);
  - #340 (Later), #379 (Later), #408 (Later), #439 and #457 (Later) all change what the benches
    print;
  - #164 changes the cards #273's benches time, so #273 is worth landing after it, though it
    doesn't wait for it;
  - #315 is worth landing after #273, which recalibrates the thread benches that time its cards,
    though #315 doesn't wait for #273;
  - #245 changes test files that #126, #131, #137, #161 and #221 change too;
  - #276 changes `run_worker()` calls in functions that #129, #219 (Later) and #229 (Later) change
    too;
  - #310 (Later) changes `run_worker()` calls in functions that #228 (Later), #266, #270 and
    #279 (Later) change too;
  - #277 (Later) changes test files that #181, #204, #219 (Later), #221, #223, #224, #227,
    #228 (Later), #229 (Later), #239, #313 and #387 (Later) change too;
  - #277 (Later), #313, #411 and #428 (Later) may all change `tests/tui/helpers.py`: #277 and #411
    what `drawn()` and `settle()` wait for, #313 how a test reads the screen's text, and #428 the
    helpers its slow tests share; #313 and #411 land as one group;
  - #404, #407 and #428 (Later) all change `tests/tui/test_writes.py`;
  - #387 (Later) and #428 (Later) both change how the TUI's tests run: #387 starts their tasks
    eagerly, as the app does, and #428 makes the twelve slowest quicker;
  - #426 (Later), #428 (Later) and #459 (Later) all change how long CI's test shards take: #426 and
    #459 the timings in `tests/durations.toml` by which `--shard` deals test files out, and #428 the
    slowest tests themselves; #459 lands after #428, so that its timings take in #428's quicker
    tests;
  - #163 and #225 both change what `v` and `Esc` do from a view;
  - #316 (Later) and #319 (Later) both change `tui/keys.py`'s key table and the keys screen's
    snapshot, whose test #411 steadies, and #456 (Later) may change that snapshot too;
  - #319 (Later) and #352 (Later) both change `docs/PLAN.md` §6.1's lines on saved views, and
    `tests/tui/test_views.py`;
  - #161, #162, #163, #204, #227, #228 (Later), #229 (Later), #282, #285 (Later), #317 (Later),
    #347, #351 (Later), #374 and #399 (Later) all change Explorer's reads or where it was left;
  - #204 and #228 (Later) both change how Explorer's tree reads a level again on a reload;
  - #228 (Later), #229 (Later), #423 and #456 (Later) all change Explorer's tree in
    `tui/widgets/explorer.py`.

## How a step gets done

1. **Pick a ticket, or a group.** Choose an open ticket whose "Builds on" tickets are all closed.
   To check one, run `gh issue view <n> --json state`. Or choose a group this file names, once
   its tickets build only on closed tickets and on each other. A group's tickets go through the
   steps below together, in one session and one pull request.
2. **Start a session.** Open a fresh Claude Code session at the repository root, and paste the
   handoff prompt from the ticket's first comment; for a group, each ticket's, in the group's
   order.
3. **Build it.** The session:
   - reads [CLAUDE.md](../CLAUDE.md) automatically;
   - reads the ticket with `gh issue view <n>` (the comments come from `--comments`);
   - reads the decisions, this roadmap, the plan and the contributing guide;
   - branches as `feature/<n>-<slug>`, a group as its first ticket's;
   - builds the core and its tests first, and the interface second.
4. **Check it's done:**
   - every acceptance criterion it can verify is ticked in its ticket's own issue. Criteria
     marked "(owner check)" stay unticked, with their steps in the pull request;
   - `ruff check`, `ruff format --check` and `pytest -W error` pass. Criteria that name Dovecot
     are verified by CI's integration job, and benchmarks run in CI's bench job;
   - each change has its line in its ticket's `changelog.d/<n>.txt`, and README is updated.
     Where a ticket's handoff prompt says `changelog.txt`, CONTRIBUTING.md's changelog rule wins;
   - a pull request is open with `Closes #<n>` once per ticket, and CI is green.
5. **Merge.** The owner reviews and merges, or approves the merge in an orchestrating session
   ([ORCHESTRATION.md](ORCHESTRATION.md)). Pull requests are squash-merged. A milestone closes when all its tickets are merged and
   the phase's exit criteria in [PLAN §7](PLAN.md#7-roadmap) are checked.

## Manual checks at the end of each phase

Agents can't reach real mail accounts, so these checks fall to the owner. Some are tickets'
"(owner check)" criteria; the others are the phase's own exit checks.

| Phase | Check | Ticket |
|---|---|---|
| 1 | Sync an account with 10,000+ messages, archive a folder, and read archived mail offline | Phase exit |
| 1 | A vault file opens in Mail.app and Quick Look, and `grep -rl` finds a message by content | #4 |
| 1 | The app reads well in your terminal with each glyph set | #30 |
| 2 | Flags stay in step with webmail through a week of daily use, and new mail appears live | Phase exit, #9 |
| 2 | Auto-detection finds your own providers' servers | #34 |
| 3 | Clear one old year of a real account, then spot-check the vault files | Phase exit |
| 3 | An exported MBOX opens in Thunderbird and Apple Mail | #17 |
| 4 | Send through two providers, and a reply threads correctly in Gmail | #18, #19 |
| 5 | OAuth sign-in with Microsoft 365 or Outlook.com, and with Gmail | #26 |

## When the plan changes

- **New work found mid-ticket:** it becomes a ticket in a phase only if it is High or Medium on
  the severity scale in [ORCHESTRATION.md](ORCHESTRATION.md#reviews), or blocks the phase's
  exit. Exit blockers include work the phase's manual checks need, and work that a later phase's
  ticket builds on or is worth landing after. Anything else is filed, if at all, in Later, a
  milestone that gates no phase ([D13](decisions.md#d13-tickets-and-workflow)); each Low keeps
  its one line in the pull request's Known limits. Give a new issue a handoff prompt in the same
  format (copy an existing one). Add it to the tables and graph above in the open pull request
  that found it; otherwise collect the session's new tickets and add them all in one docs pull
  request, never one per ticket.
- **Splitting a ticket:** close it with links to the tickets that replace it, and update this file.
- **A decision has to change:** first, a pull request that edits [decisions.md](decisions.md) and
  is approved by the owner. Only then can code rely on the new decision.
- **Architecture or data flow changes:** update [PLAN.md](PLAN.md) in the same pull request.
