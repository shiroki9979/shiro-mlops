#!/usr/bin/env bash
# Check infra/ offline: the CloudFront Function and interim Cloudflare Worker tests, then for all
# three Terraform layers (the main configuration, infra/terraform/bootstrap and
# infra/terraform/data) formatting, a committed provider lock file, configuration validation
# against the providers only, and `terraform test` plans against a mocked AWS provider; then the
# entries of the two Lambda zips the data layer's tests built. Shared by CI and `make infra-check`;
# needs node, terraform and python3 on PATH, but no state backend or AWS credentials.
#
# Usage: scripts/infra_check.sh
set -euo pipefail

if (($# != 0)); then
  echo "Usage: $0" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT
readonly TERRAFORM_DIR="${REPO_ROOT}/infra/terraform"
readonly TERRAFORM_LAYERS=("$TERRAFORM_DIR" "${TERRAFORM_DIR}/bootstrap" "${TERRAFORM_DIR}/data")

check_layer() {
  local layer_dir="$1"
  local layer="${layer_dir#"${REPO_ROOT}/"}"
  cd "$layer_dir"

  echo "==> Checking ${layer}/.terraform.lock.hcl is committed"
  # A lock file `terraform init` wrote locally passes -lockfile=readonly below, yet CI and the
  # deploy job would not see it.
  if ! git -C "$REPO_ROOT" ls-files --error-unmatch "${layer}/.terraform.lock.hcl" >/dev/null 2>&1; then
    echo "${layer}/.terraform.lock.hcl is not tracked; commit it (see docs/reference/terraform-state-and-deployment.md)" >&2
    return 1
  fi

  echo "==> Initialising ${layer} without a backend"
  # -backend=false: validation needs only the providers, not the S3 state backend or AWS
  # credentials. -lockfile=readonly: fails when the lock file is missing a provider or no longer
  # satisfies the version constraints, instead of rewriting it.
  terraform init -backend=false -input=false -lockfile=readonly

  echo "==> Validating ${layer}"
  terraform validate

  echo "==> Running Terraform tests in ${layer}"
  # Each layer's tests/ plans against mock_provider "aws", so no AWS credentials are read.
  terraform test
}

main() {
  cd "$TERRAFORM_DIR"

  echo "==> Testing CloudFront Functions"
  # Runs the CloudFront Function source that Terraform reads with file(); no dependencies needed.
  node --test "functions/*.test.mjs"

  echo "==> Testing the interim Cloudflare Worker"
  # TODO(#496): drop with infra/cloudflare-interim/ once CloudFront serves the Forecast View.
  # The tests fake S3 and the assets binding, so the directory's npm dependencies are not needed.
  (cd "${REPO_ROOT}/infra/cloudflare-interim" && node --test "src/*.test.mjs")

  echo "==> Checking Terraform formatting in every layer"
  terraform fmt -check -recursive

  local layer_dir
  for layer_dir in "${TERRAFORM_LAYERS[@]}"; do
    check_layer "$layer_dir"
  done

  echo "==> Checking the entries of the Lambda zips"
  # The data layer's terraform tests above built them with the real archive provider; the tests
  # can only see the file set handed to the provider, not what the provider wrote.
  python3 "${REPO_ROOT}/scripts/check_lambda_zip.py" --package raw_responses \
    "${TERRAFORM_DIR}/data/build/fetch.zip"
  python3 "${REPO_ROOT}/scripts/check_lambda_zip.py" --package discord \
    "${TERRAFORM_DIR}/data/build/notify-discord.zip"

  echo "Infra check passed"
}

main
