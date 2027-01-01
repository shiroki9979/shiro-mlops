# Triage Labels

> - Created: 2026-08-25
> - Last Updated: 2027-01-01

The skills speak in terms of five canonical triage roles. This file maps those roles to the actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                  |
| -------------------------- | -------------------- | ---------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue  |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent  |
| `ready-for-human`          | `ready-for-human`    | Requires human implementation            |
| `wontfix`                  | `wontfix`            | Will not be actioned                     |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table.

Edit the "Label in our tracker" column to match whatever vocabulary you actually use.

## Category labels

Category labels describe what an issue is, not where it is in triage, and combine with any role above.

| Label            | Meaning                                                                                                                                                                      |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tech-debt`      | A known shortcut or gap with an ongoing cost; see [tech-debt.md](tech-debt.md)                                                                                               |
| `ops-acceptance` | Proves a milestone with production data in the running environment, or records a restore drill; closed once the evidence is posted. See [issue-tracker.md](issue-tracker.md) |
| `local-only`     | Can't be completed without the maintainer's own machine; see [Local-only issues](#local-only-issues)                                                                         |

## Local-only issues

`ready-for-agent` and `ready-for-human` say who does the work; `local-only` says where. Apply it during triage when the deliverable itself needs something a Claude Code cloud session can't reach:

- the production database or the host's `data/`
- the host's containers, hardware or GPU
- credentials kept only on the local machine

Don't apply it when:

- the work only needs Docker or a throwaway database
- the code can be written anywhere and only its proof needs the host: move the proof to an `ops-acceptance` issue
- the issue is an `ops-acceptance` issue, which already runs in the running environment
- the issue waits for something to happen on the host first: that is a blocker or a trigger

A cloud session (`CLAUDE_CODE_REMOTE=true`) doesn't start a `local-only` issue: it stops and reports what the issue needs from the local machine. To list what a cloud session can pick up:

```bash
gh api --paginate 'repos/{owner}/{repo}/issues?state=open&labels=ready-for-agent&per_page=100' \
  --jq '.[] | select(.pull_request == null and all(.labels[].name; . != "local-only")) | {number, title}'
```
