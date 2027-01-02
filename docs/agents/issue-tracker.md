# Issue tracker: GitHub

> - Created: 2026-08-25
> - Last Updated: 2027-01-01

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Where planning and contracts live

Each kind of information has exactly one home, so nothing has to be kept in sync by hand:

| Information | Home |
| :--- | :--- |
| A work ticket: goal, scope, Definition of Done | A GitHub issue. Milestone-level work hangs off a tracking issue as sub-issues. |
| Dependencies between tickets | GitHub native issue dependencies; where they can't be set, a `Blocked by: #<n>, #<n>` line at the top of the body (see **Blocking** below). |
| What an agent builds a ticket from | The ticket's one `## Agent Brief` comment (see **Agent brief** below). |
| Whether a ticket's code is delivered | The issue's open/closed state. |
| Whether a milestone works in the running environment | An **operational acceptance** issue (below). |
| Which milestones are unfinished, what belongs to each, and progress | [GitHub Milestones](https://github.com/shiroki9979/shiro-mlops/milestones) (see **Milestones** below). |
| Milestone goals, scope and acceptance criteria | The milestone's tracking issue; criteria proven in the running environment go in its operational acceptance issue. |
| Order between milestones, and why | Native issue dependencies between the issues that wait on each other; the reason goes in the blocked issue's body. |
| What the system does now: schemas, API, schedules, task config | [`docs/reference/`](../reference/), changed in the same PR as the code it describes. |
| Why a hard-to-reverse choice was made | [`docs/adr/`](../adr/). |

**Operational acceptance (營運驗收)**: closing a ticket only means its code merged. When a milestone also has to be proven with production data in the running environment (an accumulation threshold reached, a first training run, `/tasks/{task_id}/ready` returning 200), open a separate issue titled `[營運驗收] <milestone>: <what is proven>` with the label `ops-acceptance`. Its body states the threshold, the steps, and a checklist of evidence; the evidence (command output, run IDs, responses) is posted as comments, and the issue is closed only once the evidence is in. Keep it standalone rather than a sub-issue of an already-closed tracking issue, and assign it to the milestone it proves.

The same label covers restore drills (還原演練), which prove that the on-prem backup can be restored and the ingested data rebuilt from S3. Open one standalone issue per drill, titled `[還原演練] <YYYY-MM-DD>：<reason>`, without a milestone unless the drill is part of proving one. The body template, the evidence checklist and when a drill is due are in [restore-on-prem-backup.md §13](../how-to/restore-on-prem-backup.md#13-例行事項與紀錄). Post the evidence as comments with the AWS account ID and bucket names masked, and write the next due date into the body before closing.

**Milestones**: one GitHub milestone per unfinished `M<n>`, titled `M<n>: <name>`. Its description is a one-sentence goal plus links to the tracking and operational acceptance issues; the criteria themselves stay in those issues. Assign the tracking issue, every sub-issue and the operational acceptance issues to it, including ones opened later; `scripts/tracker_links.py scan` lists an operational acceptance issue that its open milestone's description does not link. Close the milestone once all of them are closed: a closed tracking issue alone means the code merged, not that the milestone is proven. M1, M2, M5, M8 and M9 finished before milestones moved to GitHub and have none, so the next new milestone is M13.

**Agent brief**: a triaged ticket carries one `## Agent Brief` comment, written by `/triage`; it is the contract, and the body and the other comments are context. Revise it by editing that comment and adding a dated line to a `**修訂紀錄**` list at its end that says what changed and why; GitHub keeps the earlier text in the comment's edit history. A supplement posted as a new comment leaves two texts that disagree. Write a decision that binds several tickets once, in the brief of the ticket that owns it; the others link to that brief and say only what they do about it. When a change overturns a line in another ticket's brief, edit that brief in the same session. `scripts/tracker_links.py scan` lists an open ticket with more than one comment headed `## Agent Brief`.

Older docs and ADRs cite tickets as `TICKET-<nnn>`; those issues keep the ID as a title prefix (e.g. `[TICKET-403] ...`), so searching the ID finds them. New tickets are referred to by issue number only.

## Conventions

The `gh issue` and `gh pr` commands in this file need GraphQL, which Claude Code cloud sessions refuse. There, use the REST equivalent through `gh api`, e.g. `gh api repos/<owner>/<repo>/issues/<number>`.

- **Writing from a cloud session**: text written to GitHub from a Claude Code cloud session comes back altered. A link followed by a long unbroken run of text is stored inside backticks and no longer renders, and the `Generated by Claude Code` footer is appended to text that lacks it, whoever wrote it. Write issue bodies, comments and milestone descriptions with `uv run --no-project python scripts/tracker_links.py write` (`create` for a new issue, `block` for its blockers, `repair` for text GitHub already stores, `prepare` for a new PR's body): it spaces the links, refuses what cannot be saved, and reads the result back. Its `--help` holds the limits. The `Tracker Links` workflow runs `scan` weekly, which also lists links into branches that no longer exist, and the blockers, milestone descriptions and briefs that are out of step (**Blocking**, **Milestones**, **Agent brief**); `make tracker-links-check` runs it here.
- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies. In a cloud session: `scripts/tracker_links.py create --title "..." [--label <label>]... [--milestone M<n>] <body-file>`, which refuses an unknown label or milestone. Once it has printed the number the issue exists, even if it exits 1: fix that issue instead of running it again.
- **Assign to a milestone**: `gh issue create --milestone "M<n>: <name>" ...` or `gh issue edit <number> --milestone "M<n>: <name>"`. REST takes GitHub's own milestone number, which differs from `M<n>`: find it with `gh api repos/<owner>/<repo>/milestones --jq '.[] | {number, title}'`, then `gh api -X PATCH repos/<owner>/<repo>/issues/<number> -F milestone=<milestone-number>`.
- **Read an issue**: `gh issue view <number> --json number,title,body,labels,comments`.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Make an issue a sub-issue of a parent**: `gh issue create --parent <parent> ...`, or `gh issue edit <parent> --add-sub-issue <child>` afterwards (`gh` 2.94+). Older `gh`: `gh api --method POST repos/<owner>/<repo>/issues/<parent>/sub_issues -F sub_issue_id=<child-db-id>` (database id, as in **Blocking** below). Without sub-issues, put `Part of #<parent>` at the top of the child body.
- **Blocking**: GitHub's **native issue dependencies**, the canonical, UI-visible representation. Add an edge with `gh issue create --blocked-by <n>,<n> ...` or `gh issue edit <child> --add-blocked-by <blocker>` (`gh` 2.94+). Older `gh`: `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where `<blocker-db-id>` is the blocker's numeric **database id** (`gh api repos/<owner>/<repo>/issues/<n> --jq .id`, _not_ the `#number` or `node_id`). Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed. A body that lists its blockers as well, in a `## Blocked by` section or that line, names the same open issues as the native dependencies: `scripts/tracker_links.py scan` lists the ones that differ, so change both together. `scripts/tracker_links.py block <child> --by <n> <n>` does that, for open blockers; it is safe to run again after a failure.
- **Count open blockers**: `gh api repos/<owner>/<repo>/issues/<n> --jq .issue_dependencies_summary.blocked_by` (open blockers only; 0 means startable). `gh issue view <n> --json blockedBy` also lists closed blockers, so filter it: `--jq '[.blockedBy.nodes[] | select(.state == "OPEN")] | length'`.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: post the explanation with `gh issue comment <number> --body "..."`, then `gh issue close <number>`. On an already-closed issue, `gh issue close --comment` drops the comment and still exits 0.

Infer the repo from `git remote -v`; `gh` does this automatically when run inside a clone.

File issues only into the user's own repo. Never file into `mattpocock/skills` (the repo these skills come from) unless the user owns it. In a fork, `gh` can default to the upstream parent, so before the first `gh issue create` of a session, check the target with `gh repo view --json nameWithOwner` and confirm it with the user if it is not their repo.

## Branches

`dev` is the GitHub default branch and the integration branch; `main` holds releases.

- **PR base**: feature and fix PRs use base `dev`: `gh pr create --base dev`. This repo's flow takes precedence over tooling that names `main` as the PR branch.
- **Releases**: `dev` is merged into `main` through a `dev` → `main` release PR. The `Branch Flow` workflow (`.github/workflows/branch-flow.yml`, rule in `scripts/check_branch_flow.py`) fails any other PR into `main`, except a stop-loss PR.
- **Stop-loss shortcut**: a PR from another branch may go straight into `main` when every change is under `serving/` (unpin, roll back) or only deletes `tasks/<task_id>.toml` together with its `serving/` file (retire a task). Adding or modifying anything in `tasks/`, or any other file, is not a stop-loss and goes through `dev`. Branch it from `origin/main` ([ADR-0020 §2.8](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#28-主機的部署分支與更新); steps in [update the host deployment](../how-to/update-host-deployment.md#7-止損直接進-main-的-pr)).
- **Merge `main` back into `dev`**: after a stop-loss PR or a release PR merges, open a PR with head `main` and base `dev` (`gh pr create --base dev --head main`). `protect-main` requires a release PR's head to contain the latest `main` commit, so the next release cannot merge until this back-merge lands ([GitHub rulesets §2.2](../reference/github-rulesets.md#22-止損的短路與合回-dev)).
- **Closing keywords**: `Closes #n` auto-closes the issue only when the PR merges into `dev`; a PR merged into `main` leaves the issue open and forces a back-merge of `main` into `dev`.
- **Worktrees**: develop in a linked worktree (`git worktree add <path> -b <branch> dev`), never in the main checkout: on the host it is the deployment, kept on `main` and moved only by `make host-update` ([update the host deployment](../how-to/update-host-deployment.md)). Once the PR is merged, remove its git worktree (`git worktree remove <path>`) and delete the local branch.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <number>`, then `gh pr view <number> --comments` (off a TTY, `--comments` prints only the comments, not the body), and `gh pr diff <number>` for the diff.
- **List external PRs for triage**: `gh api --paginate 'repos/{owner}/{repo}/pulls?state=open' --jq '.[] | select(.author_association | IN("OWNER","MEMBER","COLLABORATOR") | not) | {number, title, author: .user.login, author_association, labels: [.labels[].name]}'`.
- **Comment / label / close**: `gh pr comment`, `gh pr edit --add-label`/`--remove-label`, `gh pr close`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either: resolve with `gh pr view 42` and fall back to `gh issue view 42`.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (see **Make an issue a sub-issue of a parent**). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: see **Blocking** under Conventions.
- **Research output**: a `wayfinder:research` ticket's findings are written to `docs/research/<YYYY-MM-DD>-<topic>.md`, merged into `dev` through a PR, and linked from the ticket and from the map's Decisions-so-far. Don't leave them on an unmerged branch: branches get deleted, and the decisions citing them lose their source.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (see **Count open blockers**, or an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me`, the session's first write.
- **Resolve**: `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.
