#!/usr/bin/env bash
# Plan one Terraform layer against the remote state, save the plan, export it as JSON and judge it
# with scripts/check_plan_safety.py. Shared by the CI `terraform-plan` and `deploy` jobs and by a
# person planning locally (docs/reference/terraform-state-and-deployment.md). It never applies:
# the deploy job applies the saved plan in a later step, only once this script has exited 0, and
# a person applies a bootstrap or data layer plan by hand.
#
# The saved plan and its JSON hold sensitive values such as the budget alert email in plain
# text, so CI keeps them on the runner and never uploads them as artifacts.
#
# The safety check runs on the host python3, not through uv: it uses only the standard library,
# and both CI jobs hold an OIDC token, so they download no uv at run time (#369).
#
# Usage: scripts/plan_terraform.sh [--layer main|bootstrap|data] [--no-changes] [--lock=false]
#                                  [--out <plan-file>] [--summary <file>] <backend-config>
#   --layer          main: infra/terraform (default); bootstrap: infra/terraform/bootstrap;
#                    data: infra/terraform/data. Naming a layer also names it in the summary.
#   --no-changes     fail on any resource or output change, not only on deletes, replaces and
#                    forgets (the release PR's rule for the layers only a person applies)
#   --lock=false     plan without the state lock (the plan role cannot write the lockfile)
#   --out            saved plan path (default tfplan in the layer's directory); JSON goes to
#                    <plan-file>.json
#   --summary        append the Markdown summary to this file (default: stdout)
#   backend-config   passed to `terraform init -backend-config=`: `bucket=<state bucket>`, or a
#                    file path relative to infra/terraform such as state.s3.tfbackend, for
#                    every layer
# Exit code: 0 passes, 1 fails the check (deletes, replaces or forgets; with --no-changes, any
# change), 2 bad arguments or plan JSON; a failing terraform command exits with its own code.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT
readonly TERRAFORM_DIR="${REPO_ROOT}/infra/terraform"

usage() {
  echo "Usage: $0 [--layer main|bootstrap|data] [--no-changes] [--lock=false]" \
    "[--out <plan-file>] [--summary <file>] <backend-config>" >&2
  exit 2
}

absolute_path() {
  if [[ "$1" == /* ]]; then
    printf '%s\n' "$1"
  else
    printf '%s\n' "${PWD}/$1"
  fi
}

PLAN_ARGS=()
CHECK_ARGS=()
LAYER_DIR="$TERRAFORM_DIR"
LAYER_NAMED=false
PLAN_FILE=""
SUMMARY_FILE=""
while (($# > 0)); do
  case "$1" in
    --layer)
      (($# >= 2)) || usage
      case "$2" in
        main) LAYER_DIR="$TERRAFORM_DIR" ;;
        bootstrap | data) LAYER_DIR="${TERRAFORM_DIR}/$2" ;;
        *) usage ;;
      esac
      LAYER_NAMED=true
      shift 2
      ;;
    --no-changes)
      CHECK_ARGS+=(--require-no-changes)
      shift
      ;;
    --lock=false)
      PLAN_ARGS+=(-lock=false)
      shift
      ;;
    --out)
      (($# >= 2)) || usage
      PLAN_FILE="$(absolute_path "$2")"
      shift 2
      ;;
    --summary)
      (($# >= 2)) || usage
      SUMMARY_FILE="$(absolute_path "$2")"
      shift 2
      ;;
    -*)
      usage
      ;;
    *)
      break
      ;;
  esac
done
(($# == 1)) || usage
# A backend file is read from infra/terraform whichever layer is planned, so every layer shares
# the one state.s3.tfbackend; a key=value pair contains `=` and is passed as is.
if [[ "$1" == *=* || "$1" == /* ]]; then
  readonly BACKEND_CONFIG="$1"
else
  readonly BACKEND_CONFIG="${TERRAFORM_DIR}/$1"
fi
PLAN_FILE="${PLAN_FILE:-${LAYER_DIR}/tfplan}"
readonly LAYER="${LAYER_DIR#"${REPO_ROOT}/"}"
if [[ $LAYER_NAMED == true ]]; then
  CHECK_ARGS+=(--label "$LAYER")
fi
readonly PLAN_ARGS CHECK_ARGS LAYER_DIR PLAN_FILE SUMMARY_FILE
readonly PLAN_JSON="${PLAN_FILE}.json"

check_plan() {
  python3 "${REPO_ROOT}/scripts/check_plan_safety.py" "${CHECK_ARGS[@]}" "$PLAN_JSON"
}

main() {
  cd "$LAYER_DIR"

  echo "==> Initialising ${LAYER} against the remote state"
  # -reconfigure: a local directory last initialised by `make infra-check` (-backend=false)
  # otherwise stops on the backend change; nothing is migrated, the remote state is used as is.
  # -lockfile=readonly: the plan uses the provider versions and hashes reviewed in the committed
  # .terraform.lock.hcl, never a newer release published since.
  terraform init -input=false -reconfigure -lockfile=readonly "-backend-config=${BACKEND_CONFIG}"

  echo "==> Planning ${LAYER}"
  terraform plan -input=false "${PLAN_ARGS[@]}" "-out=${PLAN_FILE}"

  echo "==> Exporting the saved plan as JSON"
  terraform show -json "$PLAN_FILE" > "$PLAN_JSON"

  echo "==> Checking the plan of ${LAYER}"
  if [[ -n "$SUMMARY_FILE" ]]; then
    check_plan >> "$SUMMARY_FILE"
  else
    check_plan
  fi
}

main
