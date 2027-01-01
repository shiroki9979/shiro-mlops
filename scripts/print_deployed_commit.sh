#!/usr/bin/env bash
# Print the commit a checkout is on, and nothing else. Installed on the on-prem host as the SSH
# forced command of the trial key (docs/how-to/try-host-ssh-over-tailscale.md): the checkout is
# fixed in authorized_keys, and what the client asks to run (SSH_ORIGINAL_COMMAND) is never read.
#
# Usage: print_deployed_commit.sh <checkout>
set -euo pipefail

if (($# != 1)); then
  echo "Usage: print_deployed_commit.sh <checkout>" >&2
  exit 2
fi

# git's own message names the host's path, and the client's log is public.
if ! git -C "$1" rev-parse --verify HEAD 2>/dev/null; then
  echo "Cannot read the deployed commit." >&2
  exit 1
fi
