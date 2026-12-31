"""What the Terraform data layer (infra/terraform/data) may contain.

A Terraform test cannot list a configuration's resources, so these read the resource blocks
from the layer's .tf files; infra/terraform/data/tests/ asserts the resources' attributes.
"""

from __future__ import annotations

import re
from pathlib import Path

DATA_LAYER = Path(__file__).resolve().parents[2] / "infra" / "terraform" / "data"
RESOURCE_BLOCK = re.compile(r'^resource\s+"(?P<type>[^"]+)"\s+"(?P<name>[^"]+)"', re.MULTILINE)


def _resources() -> list[tuple[str, str]]:
    return [
        (match["type"], match["name"])
        for path in sorted(DATA_LAYER.glob("*.tf"))
        for match in RESOURCE_BLOCK.finditer(path.read_text(encoding="utf-8"))
    ]


def test_the_data_layer_holds_only_the_data_layer_user() -> None:
    """No policy yet: each ticket that needs the user adds its own (issue #620)."""
    assert _resources() == [("aws_iam_user", "onprem")]


def test_terraform_never_creates_an_access_key_in_the_data_layer() -> None:
    """A person creates the data-layer user's key, so the secret never enters the state."""
    assert [name for kind, name in _resources() if kind == "aws_iam_access_key"] == []
