#!/usr/bin/env bash
# Print `docs_only=true` when a pull request changes only Markdown, else `docs_only=false`:
# lint-and-test appends the line to GITHUB_OUTPUT and skips its two pytest steps on a docs-only
# pull request (docs/reference/github-rulesets.md §2.1). The rule is scripts/check_docs_only.py
# as it is at <base-sha>, not this checkout's copy, so a PR that changes the rule is judged by
# the old one, which sees a code change and keeps the tests; a base without the rule keeps
# them too. The changes are those since the PR left its base
# branch. Needs git, with both commits in the clone, and uv.
#
# Usage: scripts/ci_docs_only.sh <base-sha> <head-sha>
set -euo pipefail

if (($# != 2)); then
  echo "Usage: $0 <base-sha> <head-sha>" >&2
  exit 2
fi

readonly BASE_SHA="$1"
readonly HEAD_SHA="$2"
readonly RULE=scripts/check_docs_only.py
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT

main() {
  cd "$REPO_ROOT"
  work_dir="$(mktemp -d)"
  trap 'rm -rf "$work_dir"' EXIT

  if ! git show "${BASE_SHA}:${RULE}" >"${work_dir}/check_docs_only.py" 2>/dev/null; then
    echo "The base commit has no ${RULE} yet; running the tests." >&2
    echo "docs_only=false"
    return
  fi
  git diff --name-status -z --no-renames "${BASE_SHA}...${HEAD_SHA}" >"${work_dir}/changes"
  uv run --no-project python -I "${work_dir}/check_docs_only.py" --changes "${work_dir}/changes"
}

main
