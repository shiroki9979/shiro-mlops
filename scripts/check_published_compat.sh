#!/usr/bin/env bash
# Check that this checkout's Forecast View still reads the published JSON fixtures
# (tests/fixtures/published/) of a base revision. The site and the exported JSON go live at
# different times (ADR-0020 §2.8), so a release must read what main's exporter publishes
# (docs/reference/data-contracts.md §6.3). Shared by CI, on PRs into main, and
# `make published-compat-check BASE=<ref>`; needs git, and pnpm with frontend/ dependencies
# installed.
#
# Usage: scripts/check_published_compat.sh <base-ref>
#   base-ref  a commit, branch or tag; fetched from origin when this clone does not have it
set -euo pipefail

if (($# != 1)) || [[ -z "$1" ]]; then
  echo "Usage: $0 <base-ref>" >&2
  exit 2
fi

readonly BASE_REF="$1"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT
readonly FIXTURES_DIR=tests/fixtures/published
readonly FORECAST_VIEW_DIR="${REPO_ROOT}/frontend/apps/forecast-view"
readonly COMPAT_TEST=tests/unit/published-compat.test.ts

resolve_base() {
  if git rev-parse --verify --quiet "${BASE_REF}^{commit}"; then
    return
  fi
  # CI checks out only the PR's merge commit, so the base commit is not in the clone yet.
  echo "==> Fetching ${BASE_REF} from origin" >&2
  git fetch --quiet --no-tags --depth=1 origin "$BASE_REF"
  git rev-parse --verify "FETCH_HEAD^{commit}"
}

main() {
  cd "$REPO_ROOT"

  local base_commit
  base_commit="$(resolve_base)"
  # A base from before the fixtures existed published no JSON this checkout must still read,
  # so the first release that brings them has nothing to be compatible with.
  if ! git cat-file -e "${base_commit}:${FIXTURES_DIR}" 2>/dev/null; then
    echo "${BASE_REF} (${base_commit}) has no ${FIXTURES_DIR}/; published JSON compatibility check skipped"
    exit 0
  fi

  previous_dir="$(mktemp -d)"
  trap 'rm -rf "$previous_dir"' EXIT
  echo "==> Extracting ${FIXTURES_DIR}/ from ${BASE_REF} (${base_commit})"
  git archive "${base_commit}:${FIXTURES_DIR}" | tar -x -C "$previous_dir"

  echo "==> Reading them with this checkout's Forecast View schemas"
  cd "$FORECAST_VIEW_DIR"
  PREVIOUS_PUBLISHED_DIR="$previous_dir" pnpm exec vitest run "$COMPAT_TEST"

  echo "Published JSON compatibility check passed"
}

main
