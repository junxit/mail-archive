# Orchestration

How one Claude Code session runs the roadmap. It starts one ticket agent per ticket, in parallel
wherever dependencies allow, each in its own git worktree. The owner approves every batch before
it starts, and every pull request before it merges.

This file is the orchestrator's protocol. Re-read it after any context compaction or restart.

## Roles

| Role | Who | Does | Never |
|---|---|---|---|
| Owner | Jade (`junxit` on GitHub) | Approves each batch; reviews each pull request on GitHub, then merges it there or approves the merge in the session; does the owner checks; makes decisions | |
| Orchestrator | One Claude Code session at the repo root, on `main` | Plans batches, starts and briefs each ticket agent in its own worktree, relays questions and review comments, verifies results, keeps branches current, merges pull requests the owner approves in the session, cleans up after every merge, reports status | Writes ticket code; merges without the owner's approval |
| Ticket agent | One background subagent per ticket | Builds its ticket in its own worktree, opens the pull request, gets CI green, reports back | Merges; touches the main checkout or another ticket's worktree; asks the owner directly |

## Where the truth lives

Nothing important lives only in the conversation, so a restarted orchestrator can rebuild its
state from these:

| What | Where |
|---|---|
| Ticket status | GitHub issues and milestones |
| What depends on what | The "Depends on" list in each issue body, mirrored in [ROADMAP.md](ROADMAP.md) |
| Work in progress | The issue's `in progress` label, a `feature/<n>-<slug>` branch, its worktree, and its pull request (with `Closes #<n>`) once opened |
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
   - the pull request is assigned to the owner. If it isn't, run
     `gh pr edit <pr> --add-assignee junxit`;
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
7. **Gate 2: hand it to the owner.** In the session, show:
   - the pull request link;
   - a short summary, at most five lines;
   - how it was verified;
   - the owner checks;
   - any review findings.

   The owner then has three choices, on GitHub or in the session:
   - merge it on GitHub (squash is the only merge the repository allows), or approve the merge
     here;
   - request changes, as inline review comments on GitHub or in the session;
   - hold.

   While the owner reviews, [watch the pull requests](#watching-pull-requests).
8. **After a merge, or on the owner's approval in the session:**
   - on approval, squash-merge exactly the head you verified. Use the pull request's title as
     the subject and the body of the ticket's own commit, so no merge commit's message or
     `Co-Authored-By` trailer reaches `main`:
     `gh pr merge <pr> --squash --match-head-commit <sha> --subject "<title> (#<pr>)" --body "<body>"`.
     GitHub deletes the branch. If the owner merged on GitHub, skip this;
   - in the main checkout, run `git pull --ff-only`;
   - remove the worktree and delete its local branch;
   - confirm the issue closed, and remove its `in progress` label
     (`gh issue edit <n> --remove-label "in progress"`). If it didn't close, close it with a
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
  it to `feature/<n>-<slug>`, and checks that it starts at `origin/main`.
- **CLAUDE.md isn't loaded** for agents in these worktrees, so the brief tells them to read it.
- **Keep track.** Put each agent's worktree path and branch on the status board. Claude Code
  asks that agent IDs stay internal, so the board names agents by ticket. The orchestrator keeps
  the IDs to resume agents. The Agent result reports the path and branch, and
  `git worktree list` shows them again after a restart.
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
  (/Users/Jade/source/junxit/mail-archive) or in another ticket's worktree.
- Run one plain command per call: no chains with ; or &&, no $( ), and no cd or -C in front.
  The worktree guard refuses compound commands it can't verify.
- Start with these steps, in your worktree. They replace the prompt's "git switch" steps:
  1. git branch -m <branch>
  2. Check that git rev-parse HEAD equals git rev-parse origin/main. If not, stop and report.
  3. Read CLAUDE.md. It isn't loaded automatically in a worktree.
  4. uv sync --locked --extra dev, then uv run pytest
- Commits follow CONTRIBUTING.md: "<type>: <summary>", with no Co-Authored-By trailers.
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

## Keeping branches current

After each merge, the other open branches fall behind `main`. GitHub then shows them as
conflicting, because each pull request adds lines to the top of `changelog.txt`, and GitHub
ignores that file's `merge=union` rule in `.gitattributes`.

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
  2. `changelog.txt` merges by itself through `merge=union`. Check that it reads sensibly.
     Resolve any other conflict by keeping both sides' intent, and change nothing else.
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
