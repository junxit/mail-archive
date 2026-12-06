# Orchestration

How one Claude Code session runs the roadmap. It starts one ticket agent per ticket, or per group
of tickets that share a pull request, in parallel wherever dependencies allow, each in its own
git worktree. The owner approves every batch before it starts, and every pull request before it
merges.

This file is the orchestrator's protocol. Re-read it after any context compaction or restart.

## Roles

| Role | Who | Does | Never |
|---|---|---|---|
| Owner | Jade (`junxit` on GitHub) | Approves each batch; reviews each pull request on GitHub, then merges it there or approves the merge in the session; does the owner checks; makes decisions | |
| Orchestrator | One Claude Code session at the repo root, on `main` | Plans batches, starts and briefs each ticket agent in its own worktree, relays questions and review comments, verifies results, keeps branches current, merges pull requests the owner approves in the session, cleans up after every merge, reports status | Writes ticket code; merges without the owner's approval |
| Ticket agent | One background subagent per ticket, or per group of tickets that share a pull request ([D13](decisions.md#d13-tickets-and-workflow)) | Builds its ticket, or each ticket in its group, in its own worktree, opens the pull request, gets CI green, reports back | Merges; touches the main checkout or another agent's worktree; asks the owner directly |

## Where the truth lives

Nothing important lives only in the conversation, so a restarted orchestrator can rebuild its
state from these:

| What | Where |
|---|---|
| Ticket status | GitHub issues and milestones |
| What depends on what | The "Depends on" list in each issue body, mirrored in [ROADMAP.md](ROADMAP.md) |
| Work in progress | The issue's `in progress` label, a `feature/<n>-<slug>` branch (a group's tickets share its first ticket's), its worktree, and its pull request (with `Closes #<n>`) once opened |
| Review feedback | The owner's comments on the pull request: inline review comments, reviews and the conversation |
| Worktrees | `git worktree list` |

## The two gates

1. **Before starting work.** Nothing is created or launched until the owner approves the batch.
2. **Before merging.** The owner reviews each pull request on GitHub. It merges only when the
   owner merges it there, or explicitly approves that pull request in this session.
   - The approval covers the state the owner reviewed. If the code changes afterwards, ask
     again. The one exception is bringing the branch up to date with no conflicts (a rebase,
     or merging `main` in when a force-push is refused), then passing CI.
   - A comment on GitHub is never an approval. The agents and the orchestrator post as the
     owner's login, so only the owner's own merge, or their approval in the session, counts.
   - Never merge with failing or pending CI.
   - Never push to `main` directly, force-push it, or rewrite its history.

## The loop

1. **Sync.** In the main checkout, run `git switch main && git pull --ff-only`. The working tree
   must be clean.
2. **Find what's ready.** Ready means an open issue with no `in progress` label, whose
   dependencies are all closed.
3. **Gate 1: propose a batch.** Ask with AskUserQuestion and `multiSelect: true`.
   - A question holds at most four options, so sort the ready tickets by lane
     ([ROADMAP.md](ROADMAP.md)). Use up to four tickets or groups per question, and up to four
     questions.
   - A group ROADMAP names is one option. It is ready once its tickets depend only on closed
     tickets and on each other.
   - For each ticket, in a group or not, give its title, what it unblocks, and any overlap.
     Tickets that change the same screens are safer one after another (ROADMAP, "Order of
     work").
   - Recommend no more than four ticket agents running at once. The owner decides.
4. **Start each approved ticket or group:**
   - add the `in progress` label to each ticket's issue, creating the label first if it doesn't
     exist;
   - start its ticket agent, one for a whole group, in its own worktree, in the background, with
     [the brief](#the-ticket-agents-brief) (see [Worktrees](#worktrees)).
5. **While agents work.** Answer factual questions from the docs yourself. Take anything that
   needs a decision to the owner.
6. **When a ticket agent reports done,** check these before going to the owner:
   - the pull request is assigned to the owner. If it isn't, run
     `gh pr edit <pr> --add-assignee junxit`;
   - CI is green on the pull request (`gh pr checks <pr>`);
   - the description has `Closes #<n>` once per ticket, and the verification steps;
   - every acceptance criterion is ticked in its ticket's own issue, except "(owner check)"
     items, which are listed in the pull request;
   - the branch is current with `main` (see
     [Keeping branches current](#keeping-branches-current));
   - the diff stays inside the ticket's Scope, or its group's tickets' Scopes, and changes to
     `docs/decisions.md` have the owner's approval;
   - new dependencies are pinned exactly, `uv.lock` is updated, and no license is GPL or AGPL;
   - each ticket's `changelog.d/<n>.txt`, and the README where needed, are updated, and the
     description has the shape [CONTRIBUTING.md](../CONTRIBUTING.md) gives.

   Then review each ticket at its tier, as [Reviews](#reviews) says, and fix or record what the
   review finds.
7. **Gate 2: hand it to the owner.** In the session, show:
   - the pull request link, and for a group, each ticket it closes;
   - a short summary, at most five lines;
   - how it was verified;
   - the owner checks;
   - its Known limits, and any follow-up tickets they need (the merge doesn't wait for
     the owner's answer on those);
   - its Calls I made ([Questions for the owner](#questions-for-the-owner)).

   The owner then has three choices, on GitHub or in the session:
   - merge it on GitHub (squash is the only merge the repository allows), or approve the merge
     here;
   - request changes, as inline review comments on GitHub or in the session;
   - hold.

   While the owner reviews, [watch the pull requests](#watching-pull-requests).
8. **After a merge, or on the owner's approval in the session:**
   - on approval, squash-merge exactly the head you verified. Use the pull request's title as
     the subject and the body of the ticket's own commit (for a group, each ticket's, in order),
     so no merge commit's message or `Co-Authored-By` trailer reaches `main`:
     `gh pr merge <pr> --squash --match-head-commit <sha> --subject "<title> (#<pr>)" --body "<body>"`.
     GitHub deletes the branch. If the owner merged on GitHub, skip this;
   - in the main checkout, run `git pull --ff-only`;
   - remove the worktree and delete its local branch;
   - confirm each ticket's issue closed, and remove its `in progress` label
     (`gh issue edit <n> --remove-label "in progress"`). If one didn't close, close it with a
     link to the pull request;
   - watch CI on `main`. If it fails, start nothing new until it's fixed;
   - rebase every other pull request still waiting for the owner (see
     [Keeping branches current](#keeping-branches-current)), and tell the owner when each is
     current again.
9. **On requested changes,** collect the owner's words: what they said in the session, or their
   comments on the pull request, with file and line for inline ones:
   - `gh api repos/junxit/mail-archive/pulls/<pr>/comments` for inline comments;
   - `gh api repos/junxit/mail-archive/pulls/<pr>/reviews` for reviews;
   - `gh api repos/junxit/mail-archive/issues/<pr>/comments` for the conversation.

   Send them, verbatim, to the same ticket agent with SendMessage. When it reports, go back to
   step 6, then reply on the pull request with what changed. If the agent can't be resumed, or
   isn't back in its worktree, follow the fallback under [Worktrees](#worktrees).
10. **Repeat** from step 1 after every merge, and whenever an agent finishes.
11. **At the end of a phase,** when every ticket in a milestone is closed, list that phase's
    manual checks from [ROADMAP.md](ROADMAP.md) and ask whether to close the milestone.

## Worktrees

Every ticket agent runs in its own git worktree, created by Claude Code's worktree isolation.
This needs Claude Code 2.1.304 or later; it was checked with 2.1.314.

- **Starting an agent.** Call the Agent tool with `subagent_type: "general-purpose"` and
  `isolation: "worktree"`. Agents always run in the background.
  - Claude Code creates the worktree under `.claude/worktrees/`, which is gitignored.
  - It branches from `origin/main`, so fetch first; step 1 of the loop does.
  - The agent's shell runs inside the worktree, and its edits to the main checkout are blocked.
- **The branch.** Claude Code names the worktree's branch itself. The brief's first step renames
  it to `feature/<n>-<slug>`, and checks that it starts at `origin/main`. A group's tickets share
  one worktree and one branch, named for the first ticket ROADMAP lists in the group.
- **CLAUDE.md isn't loaded** for agents in these worktrees, so the brief tells them to read it.
- **Keep track.** Put each agent's worktree path and branch on the status board. Claude Code
  asks that agent IDs stay internal, so the board names agents by ticket, a group's by each of
  its tickets. The orchestrator keeps the IDs to resume agents. The Agent result reports the path
  and branch, and `git worktree list` shows them again after a restart.
- **Requested changes.** Resume the same agent with SendMessage. Begin the message by asking it
  to confirm it is in its worktree, on its branch (`pwd`, `git branch --show-current`). Claude
  Code doesn't document whether a resumed agent returns to its worktree. If it isn't there, or
  the worktree is gone:
  1. If the old worktree still exists, check it has no uncommitted changes or unpushed commits,
     then remove it with `git worktree remove <path>`.
  2. Start a new ticket agent with `isolation: "worktree"` and the brief. Add this:
     `Your pull request's branch already exists. Instead of renaming, run git fetch origin, then git switch -C feature/<n>-<slug> origin/feature/<n>-<slug>`.
     Then pass on the owner's feedback.
- **After the merge,** check that the worktree is clean and that its tree matches `main`. Then
  run `git worktree unlock <path>` (Claude Code locks agent worktrees) and
  `git worktree remove <path>`. Delete the local branch with `git branch -D feature/<n>-<slug>`;
  squash merges need `-D`.
- **Never** run `git worktree prune`, or remove a worktree that has uncommitted changes or unpushed
  commits, without asking the owner.
- **Permissions.** Ticket agents' permission prompts appear in the orchestrator's session, and
  each prompt names the agent asking. Run the orchestrator in a permission mode (auto mode works)
  that lets agents edit files and run `uv`, `git` and `gh` inside their worktrees. Otherwise, the
  agents stall on prompts.

## The ticket agent's brief

Fetch the ticket's handoff prompt, which is its first comment:

```bash
gh api repos/junxit/mail-archive/issues/<n>/comments --jq '.[0].body'
```

Send the prompt whole, followed by this text. It overrides the prompt where the two differ.
Replace `<branch>` with the branch named on the prompt's `git switch -c` line, for example
`feature/3-sync-engine`.

```text
Orchestration rules for this ticket:
- You run in your own git worktree, your current directory, created from origin/main. Work only
  there. Never edit files or run commands in the main checkout
  (/Users/Jade/source/junxit/mail-archive) or in another agent's worktree.
- Run one plain command per call: no chains with ; or &&, no $( ), and no cd or -C in front.
  The worktree guard refuses compound commands it can't verify.
- Start with these steps, in your worktree. They replace the prompt's "git switch" steps:
  1. git branch -m <branch>
  2. Check that git rev-parse HEAD equals git rev-parse origin/main. If not, stop and report.
  3. Read CLAUDE.md. It isn't loaded automatically in a worktree.
  4. uv sync --locked --extra dev, then uv run pytest
- Commits follow CONTRIBUTING.md: "<type>: <summary>", with no Co-Authored-By trailers.
- Changelog: add changelog.d/<n>.txt, one line per change:
  "- Added|Changed|Fixed|Removed: <one sentence, about 150 characters at most> (#<n>)".
  Don't add to changelog.txt, even where the prompt says to.
- The pull request's description describes the current state, under these headings: what
  changed and why; Closes #<n>; how it was verified; acceptance criteria; deviations;
  Known limits; Calls I made; worth a close look. Later rounds edit them in place, with
  no "Round N" or review-fix sections. Keep it under 8,000 characters.
- You can't ask the owner directly. If you need a decision, or a dependency looks unfinished,
  stop and put the question in your final report. The orchestrator relays it.
- When you're done: push the branch, open the pull request with
  gh pr create --assignee junxit, then wait for CI with gh pr checks <pr> --watch. Fix
  failures until CI is green.
- Don't merge, don't close the issue, and don't edit other issues.
- If your branch needs main's changes, rebase it onto origin/main and push with
  git push --force-with-lease origin <branch>, run exactly like that. If that push is refused,
  start a new local branch from origin/<branch>, merge origin/main into it, rerun lint and the
  tests, push it with git push origin HEAD:<branch>, and say so in your report.
- End with this report:
  PR: <url>
  Changed: three to six bullets
  Verified: the commands you ran, with their results
  Acceptance criteria: which are ticked, which are owner checks, and which aren't met, and why
  New dependencies: name==version (license)
  Deviations from the ticket or the docs, and why
  Follow-up issues opened
  Worth a close look: where the owner should focus the review
```

For a group, fetch each ticket's prompt and send them all whole, in the order ROADMAP lists the
group, followed by the text above and then this one. `<branch>` is the first ticket's.

```text
This pull request closes a group: #<a>, #<b> and #<c>, built in that order. The rules above hold
for each of them:
- One worktree, one branch (<branch>) and one pull request. Commit each ticket's work on its
  own, so each ticket's review can read its own commits.
- Tick each ticket's acceptance criteria in its own issue, and give each its own
  changelog.d/<n>.txt. Don't close any issue, or edit one outside the group.
- The description says Closes #<n> once per ticket, and gives each ticket's acceptance criteria
  under a heading of its own. It may run about 4,000 characters over 8,000 for each ticket after
  the first.
- A blocker in one ticket holds the whole group's merge, so name any blocker first in your
  report. The report gives the acceptance criteria ticket by ticket.
```

## Reviews

Review effort follows risk, and review rounds stop. These rules come from the owner
(2026-11-08). They leave D9 and both gates as they are.

**Tiers.** Give each ticket's tier at gate 1; the owner can move it.
- In a group, each ticket keeps its own tier and gets its own review at that tier. A full-tier
  pair gets a reviewer per ticket or per area.
- Tiers bound a group ([D13](decisions.md#d13-tickets-and-workflow)): none-tier tickets go in
  groups, light ones in groups of about three at most, and full-tier ones alone, or in pairs only
  where they change the same function.

| Tier | Applies to | Review |
|---|---|---|
| Full | Tickets that write to, move or delete from a server; remove or rewrite vault files; send mail; store or use passwords or tokens; or save attachments or open links. Open ones: #8 (attachments and links), #9, #14, #15, #16, #18, #19, #20, #26, #30 (add-account), #31 and #33 | Adversarial, split by area when the pull request is large. Probes, fault injection and oracles are fine |
| Light | Everything else that changes behavior: state and search, the TUI, conversations and views, live updates, auto-detection, import and export, demo and test tooling | One reviewer, one pass: the acceptance criteria, and D9 and D20 where they apply. Probes only to confirm a suspected finding |
| None | Docs, chores, CI, test-only changes, and small fixes outside the full tier's areas (about 200 changed lines, not counting tests) that the orchestrator checks itself | None. Dependabot pull requests still wait for the owner's approval |

**Severity.**
- **High:** could lose or corrupt mail; delete from a server or the vault without a verified
  copy; send mail, write a file or open a link the user didn't confirm; expose a password or
  token; or break a D9 invariant. It counts only on a supported setup (D17), with server
  behavior that is documented or has been observed. In a full-tier ticket, any plausible way to
  delete mail without a verified copy is High, observed or not.
- **Medium:** a wrong result in normal use on a supported setup (a wrong state, a failed sync or
  archive, a crash, a misleading message on a common path), an unmet acceptance criterion, or a
  regression.
- **Low:** real but uncommon: unusual setups or layouts, server behavior nobody has observed,
  gaps that fail safe, wording on rare error paths.
- **Nit:** wording, naming, comments, test tidiness.

**Merge bar.** No open High or Medium.
- A group merges whole, so a blocker in any one of its tickets, such as an open High or Medium or
  a blocking question, holds the whole group's merge.
- Each Low becomes one line in the pull request's Known limits. It becomes a follow-up ticket
  only when it needs real work, and then in Later unless it blocks the phase's exit (see
  [When things go wrong](#when-things-go-wrong)); list those at gate 2, and the merge doesn't
  wait for the owner's answer.
- Drop Nits, except docs-only ones fixed during a round that's already running.

**Rounds.** A round is one fix pass and its re-check, and a pull request gets two at most.
- If a High is still open after two rounds, keep going, and tell the owner.
- If only Mediums are left, bring them to gate 2: another round, a follow-up ticket, or accept.
- A re-check reads only the fix commits. For each finding it says CLOSED, PARTLY or OPEN, with
  evidence, and whether the fixes broke anything or bring a High or Medium in the lines they
  change. No fresh hunt: outside the fix commits, it reports only a High.
- A fix round that changes only docs, comments or test names gets no re-check; the
  orchestrator verifies it.

**Reviewer brief.** Reviewers are read-only and get a fresh worktree:

```text
You are an independent, read-only reviewer for junxit/mail-archive. Tier: <full|light>.
<Review|Re-check> pull request #<pr> (ticket #<n>) at <sha>. <For a re-check: the fix commits
<a>..<b>, and the findings they answer, verbatim.>
- Setup: git fetch origin, then git switch --detach <sha>. Read CLAUDE.md, the ticket
  (gh issue view <n>) and the pull request (gh pr view <pr>). uv sync --locked --extra dev.
- Severity: <High, Medium, Low and Nit, as in ORCHESTRATION.md's Reviews section>. The merge
  bar is no open High or Medium.
- <Full: probes, fault injection and oracles are fine. Your area: <area>.>
  <Light: check the acceptance criteria, and D9 and D20 where they apply. Probe only to
  confirm a suspected finding.>
  <Re-check: read only the fix commits. For each finding, CLOSED, PARTLY or OPEN, with
  evidence; say whether the fixes broke anything or bring a High or Medium in the lines they
  change. Outside them, report only a High. No Nits.>
- Never commit, push or comment on GitHub. Probes go under /private/tmp/review-<pr>/. Never
  touch the owner's real config, vault, keychain or /etc/fstab: point HOME, XDG_* and TMPDIR
  at scratch directories, and vault._FSTAB at a stand-in.
- Report in under about 5,000 characters: a verdict; findings by severity, each with where,
  the scenario and the evidence, and each Low in one line; and whether anything blocks merge.
```

## Questions for the owner

A question is blocking, so the work and the merge wait for the owner, when:
- it changes `docs/decisions.md`, or what a ticket must deliver (its Scope, or the substance of
  an acceptance criterion);
- it touches D9 or credentials on a supported setup with observed behavior, and the options
  differ in safety;
- it can't be undone by a later pull request (deleting, sending, publishing, or changing GitHub
  or machine settings);
- it rests on a fact only the owner knows, unless one option is safe either way;
- or the orchestrator has no recommendation.

Anything else is non-blocking if it has a recommended option that is reversible and keeps D9.
- Take that option, and add one line to the pull request's "Calls I made" section: the
  question, the choice, and how to undo it. Tell the owner in the session, and keep going.
- It doesn't hold a merge, nor a standing merge rule's window. If the owner disagrees before
  the merge, the change goes in that pull request; after it, in a follow-up.
- Acting on non-blocking questions is a standing approval: ask for it at each session start,
  with the others.

Ask blocking questions with AskUserQuestion while the owner is at the keyboard, and in text
when they may be away. Keep everything else moving meanwhile.

## Keeping branches current

After each merge, the other open branches fall behind `main`. Each pull request writes its own
`changelog.d/` file, so they rarely conflict, but bring each one up to date before gate 2, so
CI runs on what will land. A branch that still edits `changelog.txt` can show as conflicting,
since GitHub ignores that file's `merge=union` rule in `.gitattributes`.

The owner prefers rebasing onto `main` whenever possible. Auto mode blocks force-pushes, so on
2026-10-31 the owner added two permission rules to the untracked `.claude/settings.local.json`:
- `Bash(git rebase origin/main)`;
- `Bash(git push --force-with-lease origin feature/*)`, which covers ticket branches only, never
  `main`.

Each works only when run exactly in that form, as a command of its own: not chained with `&&`,
and with no `cd` or `-C` in front.

- Before gate 2, and after every merge, ask the pull request's own ticket agent, with
  SendMessage, to do this in its worktree:
  1. `git fetch origin`. Then, for a `feature/` branch, `git rebase origin/main`. For any other
     branch, go straight to step 4.
  2. If `changelog.txt` is involved, it merges by itself through `merge=union`; check that
     it reads sensibly. Resolve any other conflict by keeping both sides' intent, and
     change nothing else.
  3. Run lint and the tests, then `git push --force-with-lease origin <branch>`.
  4. If that push is refused, or the branch isn't a `feature/` one, merge instead. Start a new
     local branch from `origin/<branch>`, run
     `git merge origin/main -m "chore: merge main into <branch>"`, rerun lint and the tests,
     and push it as a fast-forward: `git push origin HEAD:<branch>`.
  5. Wait for CI, and for `gh pr view <pr> --json mergeable,mergeStateStatus` to show
     `MERGEABLE` and `CLEAN`.
- Then check the result before merging:
  - every file without a conflict has the same diff as the version the owner reviewed;
  - each resolved file keeps both sides, and removes no line of `main`'s that the reviewed
    version didn't.

## Watching pull requests

The owner reviews on GitHub, but the agents open pull requests from the owner's own login
(`junxit`), and GitHub doesn't notify people of their own activity. So those pull requests can't
request the owner's review, and never reach the owner's notifications inbox. On 2026-10-31 the
owner chose to find them under "Assigned to you"
([github.com/pulls/assigned](https://github.com/pulls/assigned)), rather than give the agents a
separate account.

- Every pull request is assigned to the owner: the brief has agents pass `--assignee junxit`,
  and step 6 checks it.
- While any pull request waits for the owner, run a background command that polls those pull
  requests through `gh` every two minutes: their state, inline comments, reviews and
  conversation comments.
  - It ends at once when one is merged or closed.
  - It ends when new comments have stopped arriving for about six minutes, so a review in
    progress isn't relayed half-written.
- When it ends, act on what changed (step 8 or step 9), then start it again for the pull
  requests still waiting.

## Status board

After every event (a launch, a report, an approval or a merge), post a short board like this one:

```text
Running:    #2 IMAP protocol, #27 Mail generator
In review:  #1 Config, accounts, credentials and logging: PR #37, CI green, waiting for you
Ready next: #28 (once #2 merges)
Blocked:    none
Done:       Phase 1 0/12 · Phase 2 0/7 · Phase 3 0/5 · Phase 4 0/3 · Phase 5 0/7
```

## When things go wrong

- **A ticket agent can't finish.** Report why, and offer three options: retry with guidance,
  split the ticket, or defer it.
- **Auto mode blocks an agent's command.** Don't run it for the agent: that would get around
  the owner's permission settings. Take it to the owner, with a safer alternative if there is
  one.
- **New work turns up.** With the owner's approval, file a ticket with a handoff prompt in the
  same format, in the milestone D13's filing rule gives
  ([decisions.md](decisions.md#d13-tickets-and-workflow)):
  - a phase's, only for a High or Medium on the [Reviews](#reviews) scale, or for work that blocks
    the phase's exit, such as work its manual checks need, or work that a later phase's ticket
    depends on or is worth landing after;
  - otherwise Later, a milestone that gates no phase, if it is filed at all. Each Low keeps its
    one line in the pull request's Known limits.

  Add it to [ROADMAP.md](ROADMAP.md) in the open pull request that found it; otherwise collect
  the session's new tickets and add them all in one docs pull request (ROADMAP's "When the plan
  changes").
- **A decision has to change.** Ask the owner. The pull request to `docs/decisions.md` merges
  before any code relies on the change.
- **Benchmarks are slow locally.** Several agents share the machine, so local benchmark times
  mean little. Benchmarks are judged in CI's `bench` job.

## Restarting

After a context compaction, or in a new session:

1. Re-read this file, CLAUDE.md and [ROADMAP.md](ROADMAP.md).
2. Rebuild state from these four commands:
   - `gh issue list --state open --label "in progress"`
   - `gh pr list --state open`
   - `gh pr list --state merged --limit 20`, for pull requests the owner merged on GitHub while
     no orchestrator was watching. Do step 8's cleanup for each one whose worktree is still
     there.
   - `git worktree list`
3. For each ticket in progress:
   - if its pull request exists and CI is green, go to gate 2, and
     [watch it](#watching-pull-requests);
   - if it's unfinished and its agent is gone, show the owner what the worktree holds
     (`git -C <path> status` and `git -C <path> log origin/main..`). With the owner's
     go-ahead:
     1. Push its commits, and commit any uncommitted work to the ticket's branch as `wip: <what>`.
     2. Follow the fallback under [Worktrees](#worktrees), so a new ticket agent continues from
        the pushed branch.
