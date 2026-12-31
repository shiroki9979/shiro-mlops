"""Dependabot updates every Terraform layer's provider lock file.

Each layer under infra/terraform commits its own .terraform.lock.hcl, and
scripts/check_conventions.py pin-sync fails CI when their versions differ, so a layer that
Dependabot does not list would fail every provider update PR.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_dependabot_updates_every_terraform_layer() -> None:
    config = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    terraform = next(u for u in config["updates"] if u["package-ecosystem"] == "terraform")
    layers = {
        "/" + lock.parent.relative_to(REPO_ROOT).as_posix()
        for lock in (REPO_ROOT / "infra" / "terraform").glob("**/.terraform.lock.hcl")
        if ".terraform" not in lock.parent.parts
    }

    assert layers == {"/infra/terraform", "/infra/terraform/bootstrap", "/infra/terraform/data"}
    assert set(terraform["directories"]) == layers
