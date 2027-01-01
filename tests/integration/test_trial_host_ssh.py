"""Offline tests for scripts/trial_host_ssh.sh, the CI side of the host SSH trial.

``ssh`` and ``timeout`` (which wraps the port probe) are replaced by stubs on ``PATH``, so no
test opens a connection. The Actions log is public: every test also checks that no connection
detail is printed.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "trial_host_ssh.sh"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
ADDRESS = "100.64.0.99"
PROBE_PORT = "54321"
SETTINGS = {
    "HOST_LOGIN": f"operator@{ADDRESS}",
    "HOST_PUBLIC_KEY": "ssh-ed25519 AAAAhostkey",
    "SSH_PRIVATE_KEY": "-----BEGIN KEY-----\nprivate-material\n-----END KEY-----",
    "CLOSED_PORT": PROBE_PORT,
}
CONNECTION_DETAILS = ("operator", ADDRESS, "AAAAhostkey", "private-material", PROBE_PORT)

# The last argument is the requested command; absent, the last one is the login.
SSH_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_DIR/ssh_calls"
while (($#)); do
  case "$1" in
    -i) cat "$2" >"$STUB_DIR/key"; stat -c %a "$2" >"$STUB_DIR/key_mode" ;;
    UserKnownHostsFile=*) cat "${1#*=}" >"$STUB_DIR/known_hosts" ;;
  esac
  last="$1"
  shift
done
printf '%s' "$STUB_SSH_STDERR" >&2
if [[ "$last" == *@* ]]; then
  printf '%s\\n' "$STUB_COMMIT"
else
  printf '%s\\n' "$STUB_REQUESTED_OUTPUT"
fi
exit "$STUB_SSH_STATUS"
"""
TIMEOUT_STUB = """#!/usr/bin/env bash
port="${!#}"
echo "connect to $STUB_ADDRESS port $port failed" >&2
[[ " $STUB_OPEN_PORTS " == *" $port "* ]]
"""


@dataclass
class Host:
    """What the stubbed host answers."""

    stub_dir: Path
    commit: str = COMMIT
    requested_output: str = COMMIT
    status: int = 0
    stderr: str = ""
    open_ports: str = "22"
    settings: dict[str, str] = field(default_factory=lambda: dict(SETTINGS))

    def run_trial(self) -> subprocess.CompletedProcess[str]:
        inherited = {key: value for key, value in os.environ.items() if key not in SETTINGS}
        env = inherited | {
            "PATH": f"{self.stub_dir}:{os.environ['PATH']}",
            "STUB_DIR": str(self.stub_dir),
            "STUB_ADDRESS": ADDRESS,
            "STUB_COMMIT": self.commit,
            "STUB_REQUESTED_OUTPUT": self.requested_output,
            "STUB_SSH_STATUS": str(self.status),
            "STUB_SSH_STDERR": self.stderr,
            "STUB_OPEN_PORTS": self.open_ports,
            **self.settings,
        }
        return subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True, env=env, check=False
        )

    def recorded(self, name: str) -> str:
        return (self.stub_dir / name).read_text(encoding="utf-8")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    for name, content in {"ssh": SSH_STUB, "timeout": TIMEOUT_STUB}.items():
        stub = tmp_path / name
        stub.write_text(content, encoding="utf-8")
        stub.chmod(0o755)
    return Host(stub_dir=tmp_path)


def _public_log(result: subprocess.CompletedProcess[str]) -> str:
    """What a reader of the log sees: the runner consumes ``::add-mask::`` lines."""
    lines = (result.stdout + result.stderr).splitlines()
    return "\n".join(line for line in lines if not line.startswith("::add-mask::"))


def _assert_no_connection_detail(result: subprocess.CompletedProcess[str]) -> None:
    log = _public_log(result)
    assert [detail for detail in CONNECTION_DETAILS if detail in log] == []


def test_prints_the_commit_when_every_check_passes(host: Host) -> None:
    result = host.run_trial()

    assert result.returncode == 0, result.stderr
    assert f"The host is on commit {COMMIT}" in result.stdout
    _assert_no_connection_detail(result)


def test_masks_the_address_before_connecting(host: Host) -> None:
    result = host.run_trial()

    assert result.stdout.splitlines()[0] == f"::add-mask::{ADDRESS}"


def test_trusts_only_the_pinned_host_key_and_the_given_private_key(host: Host) -> None:
    host.run_trial()

    first_call = host.recorded("ssh_calls").splitlines()[0]
    for option in (
        "-F /dev/null",
        "BatchMode=yes",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=yes",
        "GlobalKnownHostsFile=/dev/null",
        "ConnectTimeout=",
    ):
        assert option in first_call
    alias, key = host.recorded("known_hosts").split(maxsplit=1)
    assert f"HostKeyAlias={alias}" in first_call
    assert key == SETTINGS["HOST_PUBLIC_KEY"] + "\n"
    assert host.recorded("key") == SETTINGS["SSH_PRIVATE_KEY"] + "\n"
    assert host.recorded("key_mode") == "600\n"


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (f"ssh: connect to host {ADDRESS} port 22: Connection timed out", "did not answer"),
        (f"ssh: connect to host {ADDRESS} port 22: Connection refused", "refused the connection"),
        (f"operator@{ADDRESS}: Permission denied (publickey).", "refused the key"),
        ("Host key verification failed.", "host key does not match"),
        (f"something new about {ADDRESS}", "exit status 255"),
    ],
)
def test_a_failed_connection_gives_the_reason_without_details(
    host: Host, stderr: str, reason: str
) -> None:
    host.status, host.stderr = 255, stderr

    result = host.run_trial()

    assert result.returncode == 1
    assert reason in result.stderr
    _assert_no_connection_detail(result)


def test_output_other_than_a_commit_fails_and_is_not_printed(host: Host) -> None:
    host.commit = f"{COMMIT} operator"

    result = host.run_trial()

    assert result.returncode == 1
    assert "not a commit" in result.stderr
    _assert_no_connection_detail(result)


def test_fails_when_the_host_runs_the_requested_command(host: Host) -> None:
    host.requested_output = "operator"

    result = host.run_trial()

    assert result.returncode == 1
    assert "ran a command other than the fixed one" in result.stderr
    _assert_no_connection_detail(result)


def test_fails_when_the_port_that_must_be_closed_is_reachable(host: Host) -> None:
    host.open_ports = f"22 {PROBE_PORT}"

    result = host.run_trial()

    assert result.returncode == 1
    assert "must not be reachable" in result.stderr
    _assert_no_connection_detail(result)


def test_a_probe_that_cannot_reach_ssh_either_proves_nothing(host: Host) -> None:
    host.open_ports = ""

    result = host.run_trial()

    assert result.returncode == 1
    assert "probe cannot reach TCP 22" in result.stderr


@pytest.mark.parametrize("name", sorted(SETTINGS))
def test_a_missing_setting_is_named_before_connecting(host: Host, name: str) -> None:
    host.settings[name] = ""

    result = host.run_trial()

    assert result.returncode == 2
    assert name in result.stderr
    assert not (host.stub_dir / "ssh_calls").exists()
    _assert_no_connection_detail(result)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HOST_LOGIN", ADDRESS),
        ("HOST_LOGIN", f"-oProxyCommand=x@{ADDRESS}"),
        ("CLOSED_PORT", "http"),
        ("CLOSED_PORT", "22"),
    ],
)
def test_a_malformed_setting_is_refused_before_connecting(
    host: Host, name: str, value: str
) -> None:
    host.settings[name] = value

    result = host.run_trial()

    assert result.returncode == 2
    assert name in result.stderr
    assert not (host.stub_dir / "ssh_calls").exists()
    _assert_no_connection_detail(result)
