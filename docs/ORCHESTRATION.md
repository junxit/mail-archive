# Orchestration

How one Claude Code session runs the roadmap. It starts one ticket agent per ticket, in parallel
wherever dependencies allow, each in its own git worktree. The owner approves every batch before
it starts, and every pull request before it merges.

This file is the orchestrator's protocol. Re-read it after any context compaction or restart.

## Roles

| Role | Who | Does | Never |
|---|---|---|---|
| Owner | Jade | Approves each batch; reviews and approves each pull request; does the owner checks; makes decisions | |
| Orchestrator | One Claude Code session at the repo root, on `main` | Plans batches, starts and briefs each ticket agent in its own worktree, relays questions, verifies results, keeps branches current, merges approved pull requests, reports status | Writes ticket code; merges without the owner's approval |
| Ticket agent | One background subagent per ticket | Builds its ticket in its own worktree, opens the pull request, gets CI green, reports back | Merges; touches the main checkout or another ticket's worktree; asks the owner directly |

## Where the truth lives

Nothing important lives only in the conversation, so a restarted orchestrator can rebuild its
state from these:

| What | Where |
|---|---|
| Ticket status | GitHub issues and milestones |
| What depends on what | The "Depends on" list in each issue body, mirrored in [ROADMAP.md](ROADMAP.md) |
| Work in progress | The issue's `in progress` label, a `feature/<n>-<slug>` branch, its worktree, and its pull request (with `Closes #<n>`) once opened |
| Worktrees | `git worktree list` |

## The two gates

1. **Before starting work.** Nothing is created or launched until the owner approves the batch.
2. **Before merging.** A pull request merges only after the owner explicitly approves that pull
   request in this session.
   - The approval covers the state the owner reviewed. If the code changes afterwards, ask
     again. The one exception is a rebase with no conflicts that passes CI.
   - Never merge with failing or pending CI.
   - Never push to `main` directly, force-push it, or rewrite its history.

## The loop

1. **Sync.** In the main checkout, run `git switch main && git pull --ff-only`. The working tree
   must be clean.
2. **Find what's ready.** Ready means an open issue with no `in progress` label, whose
   dependencies are all closed.
3. **Gate 1: propose a batch.** Ask with AskUserQuestion and `multiSelect: true`.
   - A question holds at most four options, so group the ready tickets by lane
     ([ROADMAP.md](ROADMAP.md)). Use up to four tickets per question, and up to four questions.
   - For each ticket, give its title, what it unblocks, and any overlap. Tickets that change the
     same screens are safer one after another (ROADMAP, "Order of work").
   - Recommend no more than four ticket agents running at once. The owner decides.
4. **Start each approved ticket:**
   - add the `in progress` label to its issue, creating the label first if it doesn't exist;
   - start its ticket agent in its own worktree, in the background, with
     [the brief](#the-ticket-agents-brief) (see [Worktrees](#worktrees)).
5. **While agents work.** Answer factual questions from the docs yourself. Take anything that
   needs a decision to the owner.
6. **When a ticket agent reports done,** check these before going to the owner:
   - CI is green on the pull request (`gh pr checks <pr>`);
   - the description has `Closes #<n>` and the verification steps;
   - every acceptance criterion is ticked in the issue, except "(owner check)" items, which are
     listed in the pull request;
   - the branch is current with `main` (see
     [Keeping branches current](#keeping-branches-current));
   - the diff stays inside the ticket's Scope, and changes to `docs/decisions.md` have the
     owner's approval;
   - new dependencies are pinned exactly, `uv.lock` is updated, and no license is GPL or AGPL;
   - `changelog.txt`, and the README where needed, are updated.

   Tickets that touch the safety invariants (#4, #9, #14, #20, #28 and #33) also get an
   independent review first, using either:
   - the code-review skill, run on the pull request;
   - a fresh subagent given only the diff and the ticket.

   Fix what the review finds, or report it.
7. **Gate 2: ask for the merge.** Show:
   - the pull request link;
   - a short summary, at most five lines;
   - how it was verified;
   - the owner checks;
   - any review findings.

   Offer three choices: approve and merge, request changes, or hold.
8. **On approval, merge:**
   - run `gh pr merge <pr> --squash --delete-branch`, keeping the pull request's title as the
     commit subject, with no `Co-Authored-By` trailers;
   - in the main checkout, run `git pull --ff-only`;
   - remove the worktree and delete its local branch;
   - confirm the issue closed and lost its `in progress` label. If it didn't close, close it with
     a link to the pull request;
   - watch CI on `main`. If it fails, start nothing new until it's fixed.
9. **On requested changes,** send the owner's words to the same ticket agent with SendMessage,
   then go back to step 6 when it reports. If the agent can't be resumed, or isn't back in its
   worktree, follow the fallback under [Worktrees](#worktrees).
10. **Repeat** from step 1 after every merge, and whenever an agent finishes.
11. **At the end of a phase,** when every ticket in a milestone is closed, list that phase's
    manual checks from [ROADMAP.md](ROADMAP.md) and ask whether to close the milestone.

## Worktrees

Every ticket agent runs in its own git worktree, created by Claude Code's worktree isolation.
This needs Claude Code 2.1.304 or later; it was checked with 2.1.314.

- **Starting an agent.** Call the Agent tool with `subagent_type: "general-purpose"`,
  `isolation: "worktree"` and `run_in_background: true`.
  - Claude Code creates the worktree under `.claude/worktrees/`, which is gitignored.
  - It branches from `origin/main`, so fetch first; step 1 of the loop does.
  - The agent's shell runs inside the worktree, and its edits to the main checkout are blocked.
- **The branch.** Claude Code names the worktree's branch itself. The brief's first step renames
  it to `feature/<n>-<slug>`, and checks that it starts at `origin/main`.
- **CLAUDE.md isn't loaded** for agents in these worktrees, so the brief tells them to read it.
- **Keep track.** Put each agent's ID, worktree path and branch on the status board. The Agent
  result reports the path and branch, and `git worktree list` shows them again after a restart.
- **Requested changes.** Resume the same agent with SendMessage. Begin the message by asking it
  to confirm it is in its worktree, on its branch (`pwd`, `git branch --show-current`). Claude
  Code doesn't document whether a resumed agent returns to its worktree. If it isn't there, or
  the worktree is gone:
  1. If the old worktree still exists, check it has no uncommitted changes or unpushed commits,
     then remove it with `git worktree remove <path>`.
  2. Start a new ticket agent with `isolation: "worktree"` and the brief. Add this:
     `Your pull request's branch already exists. Instead of renaming, run: git fetch origin && git switch -C feature/<n>-<slug> origin/feature/<n>-<slug>`.
     Then pass on the owner's feedback.
- **After the merge,** remove the worktree with `git worktree remove <path>`. Delete the local
  branch with `git branch -D feature/<n>-<slug>`; squash merges need `-D`.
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
  (/Users/Jade/source/junxit/mail-archive) or in another ticket's worktree.
- Start with these steps, in your worktree. They replace the prompt's "git switch" steps:
  1. git branch -m <branch>
  2. Check that git rev-parse HEAD equals git rev-parse origin/main. If not, stop and report.
  3. Read CLAUDE.md. It isn't loaded automatically in a worktree.
  4. uv sync --locked --extra dev && uv run pytest
- Commits follow CONTRIBUTING.md: "<type>: <summary>", with no Co-Authored-By trailers.
- You can't ask the owner directly. If you need a decision, or a dependency looks unfinished,
  stop and put the question in your final report. The orchestrator relays it.
- When you're done: push the branch, open the pull request with gh pr create, then wait for CI
  with gh pr checks <pr> --watch. Fix failures until CI is green.
- Don't merge, don't close the issue, and don't edit other issues.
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

## Keeping branches current

After each merge, the other open branches fall behind `main`.

- Before gate 2, rebase the pull request's branch:
  1. In its worktree, run `git fetch origin && git rebase origin/main`.
  2. Push with `git push --force-with-lease`. Only ticket branches are ever force-pushed.
  3. Wait for CI again.
- Conflicts in `changelog.txt` resolve themselves. `.gitattributes` gives that file
  `merge=union`, which keeps both sides' lines; check that the result reads sensibly.
- Any other conflict goes back to the ticket agent, to resolve in its worktree.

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
- **New work turns up.** With the owner's approval, file a ticket in the right milestone with a
  handoff prompt in the same format. Then update [ROADMAP.md](ROADMAP.md) in a pull request (see
  its section "When the plan changes").
- **A decision has to change.** Ask the owner. The pull request to `docs/decisions.md` merges
  before any code relies on the change.
- **Benchmarks are slow locally.** Several agents share the machine, so local benchmark times
  mean little. Benchmarks are judged in CI's `bench` job.

## Restarting

After a context compaction, or in a new session:

1. Re-read this file, CLAUDE.md and [ROADMAP.md](ROADMAP.md).
2. Rebuild state from these three commands:
   - `gh issue list --state open --label "in progress"`
   - `gh pr list --state open`
   - `git worktree list`
3. For each ticket in progress:
   - if its pull request exists and CI is green, go to gate 2;
   - if it's unfinished and its agent is gone, show the owner what the worktree holds
     (`git -C <path> status` and `git -C <path> log origin/main..`). With the owner's
     go-ahead:
     1. Push its commits, and commit any uncommitted work to the ticket's branch as `wip: <what>`.
     2. Follow the fallback under [Worktrees](#worktrees), so a new ticket agent continues from
        the pushed branch.
