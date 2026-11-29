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
4. **One ticket, one pull request.** Each ticket is sized for one session, and its first comment
   is a handoff prompt. Agents open the pull request and stop, and nothing merges without the
   owner's approval. An orchestrating session can run the tickets in parallel
   ([ORCHESTRATION.md](ORCHESTRATION.md)).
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
| [#4](https://github.com/junxit/mail-archive/issues/4) | .eml vault: writer, archive job, doctor and rebuild-index | [#3](https://github.com/junxit/mail-archive/issues/3) | [#5](https://github.com/junxit/mail-archive/issues/5), [#6](https://github.com/junxit/mail-archive/issues/6), [#66](https://github.com/junxit/mail-archive/issues/66), [#68](https://github.com/junxit/mail-archive/issues/68) |
| [#55](https://github.com/junxit/mail-archive/issues/55) | Login: honor LOGINDISABLED, keep password_cmd output intact and credentials out of tracebacks | [#46](https://github.com/junxit/mail-archive/issues/46) | [#71](https://github.com/junxit/mail-archive/issues/71), [#167](https://github.com/junxit/mail-archive/issues/167) |
| [#56](https://github.com/junxit/mail-archive/issues/56) | Sync: count a message whose headers can't be read | [#3](https://github.com/junxit/mail-archive/issues/3) | [#62](https://github.com/junxit/mail-archive/issues/62), [#65](https://github.com/junxit/mail-archive/issues/65), [#68](https://github.com/junxit/mail-archive/issues/68) |
| [#57](https://github.com/junxit/mail-archive/issues/57) | One-line fields: replace line breaks in subjects, names and folder names | [#3](https://github.com/junxit/mail-archive/issues/3) | [#62](https://github.com/junxit/mail-archive/issues/62) |
| [#5](https://github.com/junxit/mail-archive/issues/5) | Demo mailbox mode | [#4](https://github.com/junxit/mail-archive/issues/4), [#27](https://github.com/junxit/mail-archive/issues/27) | [#7](https://github.com/junxit/mail-archive/issues/7), [#89](https://github.com/junxit/mail-archive/issues/89) |
| [#6](https://github.com/junxit/mail-archive/issues/6) | Per-message state and search | [#4](https://github.com/junxit/mail-archive/issues/4), [#27](https://github.com/junxit/mail-archive/issues/27) | [#7](https://github.com/junxit/mail-archive/issues/7), [#78](https://github.com/junxit/mail-archive/issues/78), [#94](https://github.com/junxit/mail-archive/issues/94), [#127](https://github.com/junxit/mail-archive/issues/127), [#158](https://github.com/junxit/mail-archive/issues/158), [#159](https://github.com/junxit/mail-archive/issues/159) |
| [#62](https://github.com/junxit/mail-archive/issues/62) | Hardening: one-line log messages, unreadable replies in the session and bidi controls in generated mail | [#56](https://github.com/junxit/mail-archive/issues/56), [#57](https://github.com/junxit/mail-archive/issues/57) | [#71](https://github.com/junxit/mail-archive/issues/71) |
| [#68](https://github.com/junxit/mail-archive/issues/68) | Sync: read a header row's Message-ID as the vault does | [#4](https://github.com/junxit/mail-archive/issues/4), [#56](https://github.com/junxit/mail-archive/issues/56) | nothing yet |
| [#71](https://github.com/junxit/mail-archive/issues/71) | Login: a CAPABILITY reply imaplib can't read after LOGIN isn't a refused login | [#55](https://github.com/junxit/mail-archive/issues/55), [#62](https://github.com/junxit/mail-archive/issues/62) | nothing yet |
| [#7](https://github.com/junxit/mail-archive/issues/7) | TUI: panes, message list and keys | [#5](https://github.com/junxit/mail-archive/issues/5), [#6](https://github.com/junxit/mail-archive/issues/6) | [#8](https://github.com/junxit/mail-archive/issues/8), [#29](https://github.com/junxit/mail-archive/issues/29), [#30](https://github.com/junxit/mail-archive/issues/30), [#91](https://github.com/junxit/mail-archive/issues/91), [#92](https://github.com/junxit/mail-archive/issues/92), [#93](https://github.com/junxit/mail-archive/issues/93), [#94](https://github.com/junxit/mail-archive/issues/94), [#179](https://github.com/junxit/mail-archive/issues/179) |
| [#29](https://github.com/junxit/mail-archive/issues/29) | TUI actions: archive, search and sync | [#7](https://github.com/junxit/mail-archive/issues/7) | [#9](https://github.com/junxit/mail-archive/issues/9), [#13](https://github.com/junxit/mail-archive/issues/13) |
| [#30](https://github.com/junxit/mail-archive/issues/30) | TUI: settings, add-account, light theme, glyph sets and narrow layout | [#7](https://github.com/junxit/mail-archive/issues/7) | [#34](https://github.com/junxit/mail-archive/issues/34), [#198](https://github.com/junxit/mail-archive/issues/198) |
| [#8](https://github.com/junxit/mail-archive/issues/8) | Reader: MIME rendering, links and attachments | [#7](https://github.com/junxit/mail-archive/issues/7) | [#9](https://github.com/junxit/mail-archive/issues/9), [#10](https://github.com/junxit/mail-archive/issues/10), [#21](https://github.com/junxit/mail-archive/issues/21), [#33](https://github.com/junxit/mail-archive/issues/33), [#113](https://github.com/junxit/mail-archive/issues/113), [#165](https://github.com/junxit/mail-archive/issues/165) |

### Phase 2: Everyday client (P1)

Another try at unreadable headers, a check that a new vault's drive is mounted, matching renumbered or moved mail by its bytes, follow-ups to the config, the demo, the archive, search, its bench and the TUI, the vault bin and its follow-ups, server writes and their follow-ups, conversations and their follow-ups, Explorer and its follow-ups, unified inbox, views and their follow-ups, live updates, logins and their follow-ups, auto-detection, follow-ups to the suite and the bench themselves, and corrections to text that later changes made untrue. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#167](https://github.com/junxit/mail-archive/issues/167) | Tests: check AUTHENTICATE PLAIN keeps the password out of imaplib's command log | [#46](https://github.com/junxit/mail-archive/issues/46), [#55](https://github.com/junxit/mail-archive/issues/55) | nothing yet |
| [#65](https://github.com/junxit/mail-archive/issues/65) | Sync: fetch a minimal row's headers again | [#56](https://github.com/junxit/mail-archive/issues/56) | [#136](https://github.com/junxit/mail-archive/issues/136) |
| [#66](https://github.com/junxit/mail-archive/issues/66) | Vault: refuse to make a vault under an unmounted drive | [#4](https://github.com/junxit/mail-archive/issues/4) | [#89](https://github.com/junxit/mail-archive/issues/89) |
| [#78](https://github.com/junxit/mail-archive/issues/78) | State: match archived mail without a Message-ID after a renumbering or a move | [#6](https://github.com/junxit/mail-archive/issues/6) | [#90](https://github.com/junxit/mail-archive/issues/90) |
| [#89](https://github.com/junxit/mail-archive/issues/89) | Demo: skip the mount check for the demo's own vault | [#5](https://github.com/junxit/mail-archive/issues/5), [#66](https://github.com/junxit/mail-archive/issues/66) | nothing yet |
| [#90](https://github.com/junxit/mail-archive/issues/90) | Archive: write no second file for mail already in the vault | [#78](https://github.com/junxit/mail-archive/issues/78) | nothing yet |
| [#91](https://github.com/junxit/mail-archive/issues/91) | TUI: remember the scope switch | [#7](https://github.com/junxit/mail-archive/issues/7) | nothing yet |
| [#92](https://github.com/junxit/mail-archive/issues/92) | TUI: list retired accounts' archived mail | [#7](https://github.com/junxit/mail-archive/issues/7) | [#116](https://github.com/junxit/mail-archive/issues/116) |
| [#93](https://github.com/junxit/mail-archive/issues/93) | TUI: exit when the terminal goes away without a hangup | [#7](https://github.com/junxit/mail-archive/issues/7) | [#137](https://github.com/junxit/mail-archive/issues/137) |
| [#94](https://github.com/junxit/mail-archive/issues/94) | TUI: show sender and subject for vault copies the cache doesn't know | [#6](https://github.com/junxit/mail-archive/issues/6), [#7](https://github.com/junxit/mail-archive/issues/7) | [#131](https://github.com/junxit/mail-archive/issues/131) |
| [#113](https://github.com/junxit/mail-archive/issues/113) | Search: index opened mail without locking vault.db | [#8](https://github.com/junxit/mail-archive/issues/8) | [#166](https://github.com/junxit/mail-archive/issues/166) |
| [#127](https://github.com/junxit/mail-archive/issues/127) | Bench: steady the search bench's vault-heavy "has:attachment report" query | [#6](https://github.com/junxit/mail-archive/issues/6) | nothing yet |
| [#131](https://github.com/junxit/mail-archive/issues/131) | TUI: retry a failed start-up index | [#94](https://github.com/junxit/mail-archive/issues/94) | nothing yet |
| [#137](https://github.com/junxit/mail-archive/issues/137) | TUI: don't spin when standard input isn't a terminal | [#93](https://github.com/junxit/mail-archive/issues/93) | nothing yet |
| [#198](https://github.com/junxit/mail-archive/issues/198) | Config: place a new setting without tomlkit's private API | [#30](https://github.com/junxit/mail-archive/issues/30) | nothing yet |
| [#33](https://github.com/junxit/mail-archive/issues/33) | Vault bin: remove from vault, restore and purge | [#8](https://github.com/junxit/mail-archive/issues/8) | [#9](https://github.com/junxit/mail-archive/issues/9), [#20](https://github.com/junxit/mail-archive/issues/20), [#124](https://github.com/junxit/mail-archive/issues/124), [#128](https://github.com/junxit/mail-archive/issues/128), [#129](https://github.com/junxit/mail-archive/issues/129), [#130](https://github.com/junxit/mail-archive/issues/130), [#147](https://github.com/junxit/mail-archive/issues/147), [#148](https://github.com/junxit/mail-archive/issues/148), [#149](https://github.com/junxit/mail-archive/issues/149), [#150](https://github.com/junxit/mail-archive/issues/150) |
| [#9](https://github.com/junxit/mail-archive/issues/9) | Server writes: flags, move, delete, append and undo | [#8](https://github.com/junxit/mail-archive/issues/8), [#29](https://github.com/junxit/mail-archive/issues/29), [#33](https://github.com/junxit/mail-archive/issues/33) | [#14](https://github.com/junxit/mail-archive/issues/14), [#18](https://github.com/junxit/mail-archive/issues/18), [#176](https://github.com/junxit/mail-archive/issues/176), [#177](https://github.com/junxit/mail-archive/issues/177), [#178](https://github.com/junxit/mail-archive/issues/178), [#180](https://github.com/junxit/mail-archive/issues/180), [#203](https://github.com/junxit/mail-archive/issues/203) |
| [#124](https://github.com/junxit/mail-archive/issues/124) | Archive: skip mail removed from the vault | [#33](https://github.com/junxit/mail-archive/issues/33) | [#181](https://github.com/junxit/mail-archive/issues/181) |
| [#128](https://github.com/junxit/mail-archive/issues/128) | TUI: a vault bin view | [#33](https://github.com/junxit/mail-archive/issues/33) | [#181](https://github.com/junxit/mail-archive/issues/181) |
| [#129](https://github.com/junxit/mail-archive/issues/129) | Vault bin: remove a selection or a conversation at once | [#33](https://github.com/junxit/mail-archive/issues/33) | nothing yet |
| [#130](https://github.com/junxit/mail-archive/issues/130) | Vault bin: keep bin entries usable after vault.db is lost | [#33](https://github.com/junxit/mail-archive/issues/33) | nothing yet |
| [#147](https://github.com/junxit/mail-archive/issues/147) | Vault bin: finish a cut-short purge or removal, and say so | [#33](https://github.com/junxit/mail-archive/issues/33) | [#180](https://github.com/junxit/mail-archive/issues/180) |
| [#148](https://github.com/junxit/mail-archive/issues/148) | Vault bin: flush each directory a restore or a recovery changes | [#33](https://github.com/junxit/mail-archive/issues/33) | [#201](https://github.com/junxit/mail-archive/issues/201) |
| [#149](https://github.com/junxit/mail-archive/issues/149) | Vault bin: count an entry that can't be looked at as a problem | [#33](https://github.com/junxit/mail-archive/issues/33) | [#201](https://github.com/junxit/mail-archive/issues/201) |
| [#150](https://github.com/junxit/mail-archive/issues/150) | Vault bin: compare twins by hash, not length alone | [#33](https://github.com/junxit/mail-archive/issues/33) | nothing yet |
| [#176](https://github.com/junxit/mail-archive/issues/176) | Server writes: check what Gmail's label stores answer, as a move's is checked | [#9](https://github.com/junxit/mail-archive/issues/9) | nothing yet |
| [#177](https://github.com/junxit/mail-archive/issues/177) | IMAP guard: refuse a write whose UID set names every message | [#9](https://github.com/junxit/mail-archive/issues/9) | nothing yet |
| [#178](https://github.com/junxit/mail-archive/issues/178) | Safety: widen the AST tripwire that keeps Phase 1 code from writing to a server | [#9](https://github.com/junxit/mail-archive/issues/9) | nothing yet |
| [#203](https://github.com/junxit/mail-archive/issues/203) | Server writes: confirm a flag change without relying on what a server sends under `.SILENT` | [#9](https://github.com/junxit/mail-archive/issues/9) | nothing yet |
| [#180](https://github.com/junxit/mail-archive/issues/180) | Vault bin: record a cut-short purge on disk, in vault migration 0010 | [#9](https://github.com/junxit/mail-archive/issues/9), [#147](https://github.com/junxit/mail-archive/issues/147) | nothing yet |
| [#201](https://github.com/junxit/mail-archive/issues/201) | Vault bin: flush the deletes a purge or a discard makes before recording them | [#148](https://github.com/junxit/mail-archive/issues/148), [#149](https://github.com/junxit/mail-archive/issues/149) | nothing yet |
| [#10](https://github.com/junxit/mail-archive/issues/10) | Conversations: JWZ threading and thread view | [#8](https://github.com/junxit/mail-archive/issues/8) | [#11](https://github.com/junxit/mail-archive/issues/11), [#12](https://github.com/junxit/mail-archive/issues/12), [#19](https://github.com/junxit/mail-archive/issues/19), [#22](https://github.com/junxit/mail-archive/issues/22), [#103](https://github.com/junxit/mail-archive/issues/103), [#104](https://github.com/junxit/mail-archive/issues/104), [#114](https://github.com/junxit/mail-archive/issues/114), [#115](https://github.com/junxit/mail-archive/issues/115), [#116](https://github.com/junxit/mail-archive/issues/116), [#136](https://github.com/junxit/mail-archive/issues/136), [#157](https://github.com/junxit/mail-archive/issues/157), [#160](https://github.com/junxit/mail-archive/issues/160), [#165](https://github.com/junxit/mail-archive/issues/165) |
| [#11](https://github.com/junxit/mail-archive/issues/11) | Explorer: browse by date, sender and conversation | [#10](https://github.com/junxit/mail-archive/issues/10) | [#161](https://github.com/junxit/mail-archive/issues/161), [#162](https://github.com/junxit/mail-archive/issues/162), [#163](https://github.com/junxit/mail-archive/issues/163), [#181](https://github.com/junxit/mail-archive/issues/181) |
| [#12](https://github.com/junxit/mail-archive/issues/12) | Unified inbox, account colors and saved views | [#10](https://github.com/junxit/mail-archive/issues/10) | [#17](https://github.com/junxit/mail-archive/issues/17), [#23](https://github.com/junxit/mail-archive/issues/23), [#32](https://github.com/junxit/mail-archive/issues/32), [#132](https://github.com/junxit/mail-archive/issues/132), [#135](https://github.com/junxit/mail-archive/issues/135), [#163](https://github.com/junxit/mail-archive/issues/163) |
| [#161](https://github.com/junxit/mail-archive/issues/161) | Explorer: page a big level, and count in vault in its first read | [#11](https://github.com/junxit/mail-archive/issues/11) | [#204](https://github.com/junxit/mail-archive/issues/204) |
| [#162](https://github.com/junxit/mail-archive/issues/162) | Explorer: a wide date span exceeds SQLite's 500-term compound SELECT | [#11](https://github.com/junxit/mail-archive/issues/11) | nothing yet |
| [#163](https://github.com/junxit/mail-archive/issues/163) | Explorer: browse All Inboxes and a saved view | [#11](https://github.com/junxit/mail-archive/issues/11), [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
| [#204](https://github.com/junxit/mail-archive/issues/204) | Explorer: don't let a page read land on a level a reload replaced | [#161](https://github.com/junxit/mail-archive/issues/161) | nothing yet |
| [#103](https://github.com/junxit/mail-archive/issues/103) | Conversations: thread vault copies the header cache has no row for | [#10](https://github.com/junxit/mail-archive/issues/10) | [#157](https://github.com/junxit/mail-archive/issues/157), [#158](https://github.com/junxit/mail-archive/issues/158), [#159](https://github.com/junxit/mail-archive/issues/159), [#160](https://github.com/junxit/mail-archive/issues/160) |
| [#157](https://github.com/junxit/mail-archive/issues/157) | Conversations: thread Gmail vault-only copies by X-GM-THRID | [#10](https://github.com/junxit/mail-archive/issues/10), [#103](https://github.com/junxit/mail-archive/issues/103) | nothing yet |
| [#158](https://github.com/junxit/mail-archive/issues/158) | Search: mail-archive search threads what it indexes | [#6](https://github.com/junxit/mail-archive/issues/6), [#103](https://github.com/junxit/mail-archive/issues/103) | nothing yet |
| [#159](https://github.com/junxit/mail-archive/issues/159) | Search: is:needs-reply counts a reply that is only in the vault | [#6](https://github.com/junxit/mail-archive/issues/6), [#103](https://github.com/junxit/mail-archive/issues/103) | nothing yet |
| [#160](https://github.com/junxit/mail-archive/issues/160) | Conversations: compute VAULT_THREAD once per row | [#10](https://github.com/junxit/mail-archive/issues/10), [#103](https://github.com/junxit/mail-archive/issues/103) | nothing yet |
| [#114](https://github.com/junxit/mail-archive/issues/114) | Conversations: build a long thread's cards lazily | [#10](https://github.com/junxit/mail-archive/issues/10) | [#133](https://github.com/junxit/mail-archive/issues/133), [#134](https://github.com/junxit/mail-archive/issues/134), [#164](https://github.com/junxit/mail-archive/issues/164) |
| [#115](https://github.com/junxit/mail-archive/issues/115) | TUI: shorten garbage-collection pauses on the UI thread | [#10](https://github.com/junxit/mail-archive/issues/10) | [#164](https://github.com/junxit/mail-archive/issues/164), [#166](https://github.com/junxit/mail-archive/issues/166) |
| [#116](https://github.com/junxit/mail-archive/issues/116) | Retired accounts: search and threads from the vault alone | [#10](https://github.com/junxit/mail-archive/issues/10), [#92](https://github.com/junxit/mail-archive/issues/92) | nothing yet |
| [#133](https://github.com/junxit/mail-archive/issues/133) | Conversations: bound a j/k step's UI-thread time, and keep a hidden card's folds | [#114](https://github.com/junxit/mail-archive/issues/114) | [#202](https://github.com/junxit/mail-archive/issues/202) |
| [#134](https://github.com/junxit/mail-archive/issues/134) | Conversations: a scroll bar for the whole conversation | [#114](https://github.com/junxit/mail-archive/issues/114) | nothing yet |
| [#164](https://github.com/junxit/mail-archive/issues/164) | Conversations: fewer widgets per card | [#114](https://github.com/junxit/mail-archive/issues/114), [#115](https://github.com/junxit/mail-archive/issues/115) | nothing yet |
| [#202](https://github.com/junxit/mail-archive/issues/202) | Bench: make the j/k step bench's bound relative to its runner | [#133](https://github.com/junxit/mail-archive/issues/133) | nothing yet |
| [#136](https://github.com/junxit/mail-archive/issues/136) | Conversations: thread a minimal row by its own header | [#10](https://github.com/junxit/mail-archive/issues/10), [#65](https://github.com/junxit/mail-archive/issues/65) | nothing yet |
| [#132](https://github.com/junxit/mail-archive/issues/132) | TUI: reopen All Inboxes or a view where the TUI was left | [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
| [#135](https://github.com/junxit/mail-archive/issues/135) | Views: unique names ignoring case beyond ASCII | [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
| [#165](https://github.com/junxit/mail-archive/issues/165) | Tests: steady the suite's flakes under load | [#8](https://github.com/junxit/mail-archive/issues/8), [#10](https://github.com/junxit/mail-archive/issues/10) | [#179](https://github.com/junxit/mail-archive/issues/179) |
| [#166](https://github.com/junxit/mail-archive/issues/166) | Bench: measure the locks indexing and syncing take | [#113](https://github.com/junxit/mail-archive/issues/113), [#115](https://github.com/junxit/mail-archive/issues/115) | nothing yet |
| [#179](https://github.com/junxit/mail-archive/issues/179) | TUI: survive the reader's handlers running at start-up and on cancellation | [#7](https://github.com/junxit/mail-archive/issues/7), [#165](https://github.com/junxit/mail-archive/issues/165) | nothing yet |
| [#181](https://github.com/junxit/mail-archive/issues/181) | Text: correct six claims that later changes made untrue | [#11](https://github.com/junxit/mail-archive/issues/11), [#124](https://github.com/junxit/mail-archive/issues/124), [#128](https://github.com/junxit/mail-archive/issues/128) | nothing yet |
| [#13](https://github.com/junxit/mail-archive/issues/13) | Live updates: IDLE and periodic sync | [#29](https://github.com/junxit/mail-archive/issues/29) | [#25](https://github.com/junxit/mail-archive/issues/25), [#112](https://github.com/junxit/mail-archive/issues/112), [#151](https://github.com/junxit/mail-archive/issues/151) |
| [#112](https://github.com/junxit/mail-archive/issues/112) | Live updates: skip a refused login, own threads for watchers | [#13](https://github.com/junxit/mail-archive/issues/13) | [#125](https://github.com/junxit/mail-archive/issues/125), [#126](https://github.com/junxit/mail-archive/issues/126), [#151](https://github.com/junxit/mail-archive/issues/151), [#152](https://github.com/junxit/mail-archive/issues/152), [#153](https://github.com/junxit/mail-archive/issues/153), [#154](https://github.com/junxit/mail-archive/issues/154), [#156](https://github.com/junxit/mail-archive/issues/156) |
| [#125](https://github.com/junxit/mail-archive/issues/125) | Live updates: don't log in to open mail for an account whose login was refused | [#112](https://github.com/junxit/mail-archive/issues/112) | [#152](https://github.com/junxit/mail-archive/issues/152), [#155](https://github.com/junxit/mail-archive/issues/155), [#156](https://github.com/junxit/mail-archive/issues/156) |
| [#126](https://github.com/junxit/mail-archive/issues/126) | Live updates: restart a watcher that ended for a missing password | [#112](https://github.com/junxit/mail-archive/issues/112) | nothing yet |
| [#151](https://github.com/junxit/mail-archive/issues/151) | Archive: don't log in with a password the server refused | [#13](https://github.com/junxit/mail-archive/issues/13), [#112](https://github.com/junxit/mail-archive/issues/112) | nothing yet |
| [#152](https://github.com/junxit/mail-archive/issues/152) | Logins: read an account's password once while its login is refused | [#112](https://github.com/junxit/mail-archive/issues/112), [#125](https://github.com/junxit/mail-archive/issues/125) | nothing yet |
| [#153](https://github.com/junxit/mail-archive/issues/153) | Live updates: say a login our own code refused is ours | [#112](https://github.com/junxit/mail-archive/issues/112) | nothing yet |
| [#154](https://github.com/junxit/mail-archive/issues/154) | Live updates: a status note while a server says `[UNAVAILABLE]` | [#112](https://github.com/junxit/mail-archive/issues/112) | nothing yet |
| [#155](https://github.com/junxit/mail-archive/issues/155) | Reader: open the shown message again once a refusal ends | [#125](https://github.com/junxit/mail-archive/issues/125) | nothing yet |
| [#156](https://github.com/junxit/mail-archive/issues/156) | Logins: avoid two refused logins at start-up | [#112](https://github.com/junxit/mail-archive/issues/112), [#125](https://github.com/junxit/mail-archive/issues/125) | nothing yet |
| [#34](https://github.com/junxit/mail-archive/issues/34) | Server auto-detection | [#30](https://github.com/junxit/mail-archive/issues/30) | [#107](https://github.com/junxit/mail-archive/issues/107) |

### Phase 3: Clear the server safely (P1)

The journaled archive & delete engine, bulk operations, the backup mirror, export and import, restore and archive-everything. Exit criteria: [PLAN §7](PLAN.md#7-roadmap). Rows are in build order.

| # | Ticket | Builds on | Unblocks |
|---|---|---|---|
| [#14](https://github.com/junxit/mail-archive/issues/14) | Journaled archive & delete engine | [#9](https://github.com/junxit/mail-archive/issues/9) | [#15](https://github.com/junxit/mail-archive/issues/15), [#31](https://github.com/junxit/mail-archive/issues/31) |
| [#15](https://github.com/junxit/mail-archive/issues/15) | Bulk operations and archive & delete in the TUI | [#14](https://github.com/junxit/mail-archive/issues/14) | [#16](https://github.com/junxit/mail-archive/issues/16) |
| [#16](https://github.com/junxit/mail-archive/issues/16) | Backup mirror | [#15](https://github.com/junxit/mail-archive/issues/15) | nothing yet |
| [#17](https://github.com/junxit/mail-archive/issues/17) | Export and import: MBOX and .eml | [#12](https://github.com/junxit/mail-archive/issues/12) | nothing yet |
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
        T203["203. Flag changes checked by an owed reply"]
        T180["180. Cut-short purges written down"]
        T201["201. The bin's deletes flushed first"]
        T10["10. Conversations"]
        T11["11. Explorer"]
        T12["12. Unified inbox and views"]
        T132["132. Reopen All Inboxes or a view"]
        T135["135. View names unique beyond ASCII"]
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
        T34["34. Server auto-detection"]
        T103["103. Vault copies in their threads"]
        T114["114. Long threads' cards made lazily"]
        T115["115. Shorter collection pauses"]
        T116["116. Retired accounts' search and threads"]
        T133["133. Bounded j and k steps, kept folds"]
        T134["134. Whole-conversation scroll bar"]
        T136["136. Minimal rows threaded by their header"]
        T157["157. Gmail vault copies by X-GM-THRID"]
        T158["158. The command line's search threads"]
        T159["159. Vault-only replies end needs-reply"]
        T160["160. A row's thread worked out once"]
        T161["161. Explorer pages a big level"]
        T162["162. Explorer's wide date spans"]
        T163["163. Explorer browses views"]
        T204["204. Pages kept off a reloaded level"]
        T164["164. Fewer widgets per card"]
        T202["202. A relative bound on j and k steps"]
        T165["165. Steadier tests under load"]
        T166["166. Benches for the locks held"]
        T167["167. No password in imaplib's log"]
        T179["179. Handlers safe at start and quit"]
        T181["181. Six claims made true"]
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
    T10 --> T136
    T65 --> T136
    T12 --> T132
    T12 --> T135
    T11 --> T161
    T11 --> T162
    T11 --> T163
    T12 --> T163
    T161 --> T204
    T10 --> T157
    T103 --> T157
    T6 --> T158
    T103 --> T158
    T6 --> T159
    T103 --> T159
    T10 --> T160
    T103 --> T160
    T114 --> T164
    T115 --> T164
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
    T9 --> T14
    T9 --> T176
    T9 --> T177
    T9 --> T178
    T9 --> T203
    T14 --> T15
    T15 --> T16
    T12 --> T17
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
    T30 --> T34
    T30 --> T198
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

**After Phase 1,** these lanes can run in parallel:

| Lane | Order |
|---|---|
| Server writes and safe deletion | #33 → #9 (also needs #29) → #14 → #15 → #16; #14 → #31 |
| Server writes' follow-ups | #9 → #176, #177, #178 and #203 |
| The vault bin's follow-ups | #33 → #124, #128, #129, #130, #147, #148, #149 and #150; #180 after #147 and #9; #201 after #148 and #149 |
| Compose | #9 → #18 → #19 (also needs #10) → #20 (also needs #33) |
| Conversations and views | #10 → #11, #12, #103, #114, #115, #116 (also needs #92) and #136 (also needs #65); #114 → #133 → #134, both after #115; #202 after #133; #164 after #114 and #115; #103 → #157 and #160 (also needing #10), and #158 and #159 (also needing #6); #12 → #17, #23, #32, #132 and #135 |
| Explorer's follow-ups | #11 → #161 and #162; #204 after #161; #163 after #11 and #12 |
| Live updates and logins | #13 (after #29) → #25 and #112; #112 → #125, #126, #153, #154 and #151 (also needs #13); #125 → #155, and #152 and #156 (also needing #112) |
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

#198, which places a new setting of the look in the config file with tomlkit's public API only,
builds only on #30, part of Phase 1, so it can start at once.

**Phases are milestones, not gates.** A ticket can start as soon as everything it builds on is
merged. A phase is done only when its manual checks (below) pass.

**Running tickets in parallel:**
- Give each ticket its own worktree or clone.
- Tickets that change the same screens are safer in sequence:
  - #29 and #30 both extend #7's app;
  - #11 and #12 both change the sidebar and the message list;
  - #56 and #57 both change what `mail-archive sync` prints;
  - #103 and #116 both change how the list gathers vault copies into conversations;
  - #103 and #136 both add threading headers that the header cache's rows lack;
  - #114, #115, #133, #134 and #164 all change the thread view's cards, and are built in that
    order;
  - #124 and #129 both change what a removal from the vault does;
  - #129 and #181 both change `ConfirmRemoval`'s words;
  - #128 and #130 both change what the vault bin lists;
  - #125 and #126 both change how live updates log in;
  - #176 changes `core/writes.py`'s moves, which #14's engine reuses;
  - #176 and #203 both change how `core/writes.py` reads what a store answers;
  - #147, #148, #149, #150, #180 and #201 all change `core/bin.py`'s recover and restore paths;
  - #151, #152 and #156 all change how a login is made;
  - #155 and #179 both change how the app opens the reader's message;
  - #157, #158, #159 and #160 all change how vault copies are threaded or searched;
  - #161, #162, #163 and #204 all change Explorer's reads.

## How a step gets done

1. **Pick a ticket.** Choose an open ticket whose "Builds on" tickets are all closed. To check
   one, run `gh issue view <n> --json state`.
2. **Start a session.** Open a fresh Claude Code session at the repository root, and paste the
   handoff prompt from the ticket's first comment.
3. **Build it.** The session:
   - reads [CLAUDE.md](../CLAUDE.md) automatically;
   - reads the ticket with `gh issue view <n>` (the comments come from `--comments`);
   - reads the decisions, this roadmap, the plan and the contributing guide;
   - branches as `feature/<n>-<slug>`;
   - builds the core and its tests first, and the interface second.
4. **Check it's done:**
   - every acceptance criterion it can verify is ticked in the issue. Criteria marked
     "(owner check)" stay unticked, with their steps in the pull request;
   - `ruff check`, `ruff format --check` and `pytest -W error` pass. Criteria that name Dovecot
     are verified by CI's integration job, and benchmarks run in CI's bench job;
   - each change has its line in `changelog.d/<n>.txt`, and README is updated. Where a
     ticket's handoff prompt says `changelog.txt`, CONTRIBUTING.md's changelog rule wins;
   - a pull request is open with `Closes #<n>`, and CI is green.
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

- **New work found mid-ticket:** open a new issue in the right milestone. Give it a handoff prompt
  in the same format (copy an existing one). Add it to the tables and graph above in the open
  pull request that found it; otherwise collect the session's new tickets and add them all in
  one docs pull request, never one per ticket.
- **Splitting a ticket:** close it with links to the tickets that replace it, and update this file.
- **A decision has to change:** first, a pull request that edits [decisions.md](decisions.md) and
  is approved by the owner. Only then can code rely on the new decision.
- **Architecture or data flow changes:** update [PLAN.md](PLAN.md) in the same pull request.
