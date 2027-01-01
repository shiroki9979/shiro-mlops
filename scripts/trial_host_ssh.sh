#!/usr/bin/env bash
# CI side of the host SSH trial (#660): over the tailnet, read the commit the on-prem host is on
# and check that the key and the tailnet policy allow nothing else. Called by
# .github/workflows/host-ssh-trial.yml; the setup is docs/how-to/try-host-ssh-over-tailscale.md.
#
# The Actions log is public. Whatever ssh, the probe or the host prints can name the host, so it
# is never passed on: a failure is reported in this script's own words.
#
# Environment:
#   HOST_LOGIN       <user>@<tailnet IP address> of the host
#   HOST_PUBLIC_KEY  the host's SSH public key, "<type> <base64>"
#   SSH_PRIVATE_KEY  the trial's private key
#   CLOSED_PORT      a port other than 22 that the host listens on and the tailnet policy blocks
set -euo pipefail

readonly SSH_PORT=22
readonly HOST_KEY_ALIAS=trial-host
readonly CONNECT_TIMEOUT_SECONDS=15
readonly EXIT_BAD_SETTING=2

main() {
  require_settings
  address="${HOST_LOGIN#*@}"
  # The user name is left unmasked: where it is part of the repository's name, masking it in the
  # checkout step's output would reveal it.
  echo "::add-mask::${address}"
  work_dir="$(mktemp -d)"
  trap 'rm -rf "$work_dir"' EXIT
  write_credentials

  commit="$(read_host)"
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "The host's answer is not a commit."
  echo "The host is on commit ${commit}"

  requested="$(read_host echo the-requested-command-ran)"
  [[ "$requested" == "$commit" ]] || fail "The host ran a command other than the fixed one."
  echo "Asked for another command, the host still ran only the fixed one"

  # Without this control, a probe that never works would pass as a closed port.
  can_connect "$SSH_PORT" || fail "The probe cannot reach TCP ${SSH_PORT}, so it proves nothing about other ports."
  ! can_connect "$CLOSED_PORT" || fail "The port in CLOSED_PORT is reachable; it must not be reachable from CI."
  echo "The port in CLOSED_PORT is not reachable from CI"
}

require_settings() {
  local name
  for name in HOST_LOGIN HOST_PUBLIC_KEY SSH_PRIVATE_KEY CLOSED_PORT; do
    [[ -n "${!name:-}" ]] || bad_setting "${name} is not set."
  done
  [[ "$HOST_LOGIN" =~ ^[A-Za-z_][A-Za-z0-9_.-]*@[0-9A-Fa-f.:]+$ ]] ||
    bad_setting "HOST_LOGIN is not <user>@<IP address>."
  [[ "$CLOSED_PORT" =~ ^[1-9][0-9]{0,4}$ && "$CLOSED_PORT" -le 65535 && "$CLOSED_PORT" -ne "$SSH_PORT" ]] ||
    bad_setting "CLOSED_PORT is not a port other than ${SSH_PORT}."
}

write_credentials() {
  (
    umask 077
    printf '%s\n' "$SSH_PRIVATE_KEY" >"${work_dir}/key"
    printf '%s %s\n' "$HOST_KEY_ALIAS" "$HOST_PUBLIC_KEY" >"${work_dir}/known_hosts"
  )
}

# Print what the host answers to the given command, or to none.
read_host() {
  local status=0
  ssh -n -T -F /dev/null -i "${work_dir}/key" -p "$SSH_PORT" \
    -o BatchMode=yes \
    -o IdentitiesOnly=yes \
    -o PreferredAuthentications=publickey \
    -o StrictHostKeyChecking=yes \
    -o HostKeyAlias="$HOST_KEY_ALIAS" \
    -o UserKnownHostsFile="${work_dir}/known_hosts" \
    -o GlobalKnownHostsFile=/dev/null \
    -o ConnectTimeout="$CONNECT_TIMEOUT_SECONDS" \
    -o ServerAliveInterval=5 \
    "$HOST_LOGIN" "$@" 2>"${work_dir}/ssh_error" || status=$?
  ((status == 0)) || fail "Cannot read from the host: $(failure_reason "$status")."
}

failure_reason() {
  case "$(<"${work_dir}/ssh_error")" in
    *"timed out"* | *"No route to host"*) echo "it did not answer (offline, or blocked by the tailnet policy)" ;;
    *"Connection refused"*) echo "it refused the connection (sshd is not running)" ;;
    *"Permission denied"*) echo "it refused the key" ;;
    *"Host key verification failed"*) echo "its host key does not match HOST_PUBLIC_KEY" ;;
    *) echo "exit status $1" ;;
  esac
}

can_connect() {
  # shellcheck disable=SC2016 # the inner bash expands its own arguments
  timeout "$CONNECT_TIMEOUT_SECONDS" bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$address" "$1" 2>/dev/null
}

bad_setting() {
  echo "::error::$1" >&2
  exit "$EXIT_BAD_SETTING"
}

fail() {
  echo "::error::$1" >&2
  exit 1
}

main
