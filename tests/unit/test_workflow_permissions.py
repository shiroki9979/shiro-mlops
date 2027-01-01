"""GitHub Actions workflows state their token permissions instead of inheriting the repo default.

The repository is public (ADR-0016): every job runs third-party actions and package installs,
so a job gets a write-scoped ``GITHUB_TOKEN`` or an OIDC token only where it says so. A job
that does get an OIDC token installs no packages, since any step in it can request the token.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
WORKFLOWS = sorted([*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")])
READ_ONLY = {"contents": "read"}
# 只有這兩個 job 以 OIDC 取得 AWS 角色（docs/reference/terraform-state-and-deployment.md 第 3 節）。
JOBS_ASSUMING_AN_AWS_ROLE = {("ci.yml", "terraform-plan"), ("ci.yml", "deploy")}
# 這個 job 以 OIDC 加入 tailnet（docs/how-to/try-host-ssh-over-tailscale.md），AWS 角色不信任它的 sub。
JOB_JOINING_THE_TAILNET = ("host-ssh-trial.yml", "read-deployed-commit")
JOBS_WITH_AN_OIDC_TOKEN = JOBS_ASSUMING_AN_AWS_ROLE | {JOB_JOINING_THE_TAILNET}
# 持有 OIDC token 的 job 只能用這些 action；其餘第三方程式碼都能請求 token 或讀到匯出的 AWS_*。
ACTIONS_ALLOWED_WITH_AN_AWS_ROLE = {
    "actions/checkout",
    "actions/download-artifact",
    "aws-actions/configure-aws-credentials",
    "hashicorp/setup-terraform",
}
ACTIONS_ALLOWED_ON_THE_TAILNET = {"actions/checkout", "tailscale/github-action"}
PACKAGE_INSTALLERS = re.compile(r"\b(?:pnpm|npm|npx|yarn|corepack|uvx?|pipx?|pip3)\b")
CALLED_SCRIPT = re.compile(r"\bscripts/[\w.-]+\.sh\b")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_workflows_are_found() -> None:
    assert [path.name for path in WORKFLOWS] == [
        "branch-flow.yml",
        "ci.yml",
        "host-ssh-trial.yml",
        "tracker-links.yml",
    ]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_workflow_token_defaults_to_read_only_or_nothing(path: Path) -> None:
    permissions = _load(path).get("permissions")

    assert permissions in ({}, READ_ONLY), (
        f"{path.name} must declare top-level `permissions` of at most contents: read; "
        "without it every job inherits the repository default, which may be read and write"
    )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_only_the_oidc_jobs_ask_for_more_than_the_workflow_default(path: Path) -> None:
    jobs = _load(path)["jobs"]

    widened = {
        (path.name, name): job["permissions"] for name, job in jobs.items() if "permissions" in job
    }

    assert set(widened) <= JOBS_WITH_AN_OIDC_TOKEN
    for permissions in widened.values():
        assert permissions == {"contents": "read", "id-token": "write"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_runs_on_pull_request_target(path: Path) -> None:
    """That trigger runs with the base repository's secrets on code a fork controls."""
    # PyYAML reads the bare key `on` as the boolean True.
    document = _load(path)
    triggers = document.get("on", document.get(True))

    assert "pull_request_target" not in triggers


def _jobs_with_an_oidc_token() -> list[tuple[str, str, dict]]:
    return [
        (path.name, name, job)
        for path in WORKFLOWS
        for name, job in _load(path)["jobs"].items()
        if job.get("permissions", {}).get("id-token") == "write"
    ]


def _code_lines(script: Path) -> list[str]:
    lines = script.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if not line.lstrip().startswith("#")]


def test_the_jobs_with_an_oidc_token_are_the_known_ones() -> None:
    assert {(workflow, name) for workflow, name, _ in _jobs_with_an_oidc_token()} == (
        JOBS_WITH_AN_OIDC_TOKEN
    )


@pytest.mark.parametrize(
    ("job", "allowed_actions"),
    [
        pytest.param(
            job,
            ACTIONS_ALLOWED_ON_THE_TAILNET
            if (workflow, name) == JOB_JOINING_THE_TAILNET
            else ACTIONS_ALLOWED_WITH_AN_AWS_ROLE,
            id=f"{workflow}:{name}",
        )
        for workflow, name, job in _jobs_with_an_oidc_token()
    ],
)
def test_a_job_with_an_oidc_token_installs_no_packages(job: dict, allowed_actions: set) -> None:
    """A compromised npm or PyPI package could otherwise assume the job's AWS role (#369)."""
    actions = {step["uses"].split("@")[0] for step in job["steps"] if "uses" in step}
    commands = [step["run"] for step in job["steps"] if "run" in step]
    scripts = {
        REPO_ROOT / match for command in commands for match in CALLED_SCRIPT.findall(command)
    }
    installs = [
        line
        for line in [*commands, *(line for script in scripts for line in _code_lines(script))]
        if PACKAGE_INSTALLERS.search(line)
    ]

    assert actions <= allowed_actions
    assert installs == []


def test_the_host_ssh_trial_runs_only_by_hand_behind_its_environment() -> None:
    workflow, name = JOB_JOINING_THE_TAILNET
    document = _load(WORKFLOWS_DIR / workflow)

    assert set(document.get("on", document.get(True))) == {"workflow_dispatch"}
    assert set(document["jobs"]) == {name}
    assert document["jobs"][name]["environment"] == "host-ssh-trial"


def test_joining_the_tailnet_stores_no_tailscale_key_and_logs_no_host() -> None:
    """The Actions log is public; `ping` prints the host, and only `quiet` keeps the rest silent."""
    workflow, name = JOB_JOINING_THE_TAILNET
    steps = _load(WORKFLOWS_DIR / workflow)["jobs"][name]["steps"]
    inputs = next(s["with"] for s in steps if "tailscale/github-action@" in s.get("uses", ""))

    assert inputs["log-mode"] == "quiet"
    assert {"audience", "oauth-client-id"} <= set(inputs)
    assert not {"authkey", "oauth-secret", "ping"} & set(inputs)


def test_only_the_dev_branch_of_this_repository_counts_as_a_release() -> None:
    """A fork's branch named ``dev`` is a fork PR like any other (ADR-0016), judged as a stop-loss."""
    job = _load(WORKFLOWS_DIR / "branch-flow.yml")["jobs"]["pr-base-branch"]
    release = job["env"]["IS_RELEASE"]
    judged = next(step for step in job["steps"] if "ci_branch_flow.sh" in step.get("run", ""))

    assert "github.head_ref == 'dev'" in release
    assert "github.event.pull_request.head.repo.full_name == github.repository" in release
    assert all("head_ref" not in step.get("if", "") for step in job["steps"])
    assert judged["env"]["HEAD_REF"] == "${{ github.event.pull_request.head.label }}"


def test_a_docs_only_pr_skips_only_the_pytest_steps_of_lint_and_test() -> None:
    steps = _load(WORKFLOWS_DIR / "ci.yml")["jobs"]["lint-and-test"]["steps"]
    skipped_on_docs = [step["name"] for step in steps if "docs_only" in str(step.get("if", ""))]
    runs_pytest = [
        step["name"]
        for step in steps
        if re.search(r"\bpytest\b|\bmake test\b", str(step.get("run", "")))
    ]

    assert (
        skipped_on_docs
        == runs_pytest
        == [
            "Run unit & integration tests",
            "Run lab workspace tests",
        ]
    )
    assert all(step["if"] == "steps.scope.outputs.docs_only != 'true'" for step in steps[-2:])
    decides = [step for step in steps if step.get("id") == "scope"]
    assert len(decides) == 1
    assert decides[0]["if"] == "github.event_name == 'pull_request'"
    assert "scripts/ci_docs_only.sh" in decides[0]["run"]
