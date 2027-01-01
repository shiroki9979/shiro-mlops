#!/usr/bin/env bash
# Run every TimescaleDB test against a throwaway container: the files under tests/integration/
# named test_data_explorer_timescaledb*.py or test_timescaledb_*.py, which `make test` skips
# because it sets neither URI variable below. Fails when a test is skipped here, so a missing
# variable cannot pass as a green run. Shared by CI and `make timescaledb-test`; needs Docker.
#
# Usage: scripts/run_timescaledb_tests.sh [pytest arguments...], e.g. -k fetch_time
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT
readonly CONTAINER="shiro-timescaledb-tests-$$"
# The fixtures in tests/integration/conftest.py accept only a local database of this name.
readonly DATABASE="pagination_acceptance"

main() {
  cd "$REPO_ROOT"
  require_docker_daemon
  work_dir="$(mktemp -d)"
  trap cleanup EXIT

  start_database
  run_tests "$@"
  fail_on_skipped_tests
}

# The start command runs dockerd itself: in a cloud container `service docker start` fails on a
# ulimit, and `service` drops the proxy variables dockerd needs to pull the image.
require_docker_daemon() {
  if docker version >/dev/null; then
    return
  fi
  cat >&2 <<'MESSAGE'

The Docker daemon does not answer. On your own machine, start Docker the way you usually do.
In a cloud session Docker is installed but not started: run this, which waits until it answers,
then run the tests again.

  (dockerd >/tmp/dockerd.log 2>&1 &); timeout 60 sh -c 'until docker version; do sleep 1; done' >/dev/null 2>&1 || tail /tmp/dockerd.log
MESSAGE
  exit 1
}

start_database() {
  # The image must match the postgres service image in docker/docker-compose.yml
  # (scripts/check_conventions.py pin-sync); Dependabot updates only the compose copy.
  docker run --rm -d --name "$CONTAINER" \
    -e POSTGRES_PASSWORD=postgres \
    -e POSTGRES_DB="$DATABASE" \
    -p 127.0.0.1::5432 \
    timescale/timescaledb:2.28.3-pg15@sha256:6343bdc87ca132c6b53acb26113a6bad1821d188fa39975a745f32ddd9757634 >/dev/null

  # The image's init step runs a temporary server on the Unix socket only, then restarts;
  # probing over TCP waits for the final server instead of the temporary one.
  for _ in {1..30}; do
    if database_is_ready >/dev/null 2>&1; then
      return
    fi
    sleep 1
  done
  database_is_ready >/dev/null
}

database_is_ready() {
  docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres -d "$DATABASE"
}

run_tests() {
  local port uri
  port="$(docker port "$CONTAINER" 5432/tcp | sed 's/.*://')"
  uri="postgresql+psycopg2://postgres:postgres@127.0.0.1:${port}/${DATABASE}"
  DATA_EXPLORER_TIMESCALE_URI="$uri" TIMESCALE_INTEGRATION_URI="$uri" \
    uv run pytest -q -rs --junitxml="${work_dir}/report.xml" \
    tests/integration/test_data_explorer_timescaledb*.py tests/integration/test_timescaledb_*.py "$@"
}

# Reads the JUnit report, not pytest's summary line, which an extra -q leaves out.
fail_on_skipped_tests() {
  if [[ ! -s "${work_dir}/report.xml" ]]; then
    echo "pytest left no report, so skipped tests cannot be ruled out" >&2
    exit 1
  fi
  if grep --quiet '<skipped type="pytest.skip"' "${work_dir}/report.xml"; then
    echo "TimescaleDB tests were skipped; every one of them must run here" >&2
    exit 1
  fi
}

# -v also removes the anonymous data volume the image declares, which --rm leaves behind when
# the container is removed by force.
cleanup() {
  local status=$?
  rm -rf "$work_dir"
  docker rm -fv "$CONTAINER" >/dev/null || status=1
  exit "$status"
}

main "$@"
