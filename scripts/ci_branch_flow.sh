#!/usr/bin/env bash
# Judge a PR into main whose head is not this repository's dev: it passes only as a stop-loss
# (docs/reference/github-rulesets.md §2.2). The rule is scripts/check_branch_flow.py as it is at
# <base-sha>, not this checkout's copy, so a PR cannot loosen the rule it is judged by by
# accident; a base without the rule blocks every such PR. Shared by CI
# (.github/workflows/branch-flow.yml) and `make branch-flow-check`; needs git, with both commits
# in the clone, and uv.
#
# Usage: scripts/ci_branch_flow.sh <base-ref> <head-ref> <base-sha> <head-sha>
#   base-ref  the PR's base branch (main)
#   head-ref  the PR's head as its label (owner:branch), so a fork's dev is not taken for dev
#   base-sha  the base commit the rule is read from; head-sha  the PR's head commit
set -euo pipefail

if (($# != 4)); then
  echo "Usage: $0 <base-ref> <head-ref> <base-sha> <head-sha>" >&2
  exit 2
fi

readonly BASE_REF="$1"
readonly HEAD_REF="$2"
readonly BASE_SHA="$3"
readonly HEAD_SHA="$4"
readonly RULE=scripts/check_branch_flow.py
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT

main() {
  cd "$REPO_ROOT"
  work_dir="$(mktemp -d)"
  trap 'rm -rf "$work_dir"' EXIT

  if ! git show "${BASE_SHA}:${RULE}" >"${work_dir}/check_branch_flow.py" 2>/dev/null; then
    echo "::error title=Wrong PR base branch::The base commit has no ${RULE} yet, so only dev releases go into main. Retarget this PR to dev; see docs/agents/issue-tracker.md#branches."
    exit 1
  fi
  git diff --name-status -z --no-renames "${BASE_SHA}...${HEAD_SHA}" >"${work_dir}/changes"
  uv run --no-project python -I "${work_dir}/check_branch_flow.py" \
    --base-ref "$BASE_REF" --head-ref "$HEAD_REF" --changes "${work_dir}/changes"
}

main
