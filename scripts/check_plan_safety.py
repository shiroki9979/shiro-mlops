"""Decide whether CI may apply a saved Terraform plan, and summarise it as Markdown.

Input is the output of `terraform show -json <saved plan>`. By default the plan is safe unless
it deletes, replaces or forgets a resource. With --require-no-changes, for the layers only a
person applies, it passes only when no resource and no output changes.
Exit code: 0 when the plan passes, 1 when it does not, 2 for invalid arguments or JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

SAFE_ACTIONS = frozenset({"no-op", "create", "read", "update"})
UNCHANGED_RESOURCE_ACTIONS = frozenset({"no-op", "read"})
UNCHANGED_OUTPUT_ACTIONS = frozenset({"no-op"})
REPLACE_LABELS: dict[tuple[str, ...], str] = {
    ("delete", "create"): "replace (delete, then create)",
    ("create", "delete"): "replace (create, then delete)",
}


class ResourceChange(NamedTuple):
    address: str
    actions: tuple[str, ...]

    @property
    def is_safe(self) -> bool:
        return set(self.actions) <= SAFE_ACTIONS

    @property
    def display_action(self) -> str:
        return REPLACE_LABELS.get(self.actions, "+".join(self.actions))


class OutputChange(NamedTuple):
    name: str
    actions: tuple[str, ...]


class Plan(NamedTuple):
    resources: list[ResourceChange]
    outputs: list[OutputChange]


def find_violations(changes: list[ResourceChange]) -> list[ResourceChange]:
    return [change for change in changes if not change.is_safe]


def heading(title: str, layer: str | None) -> str:
    return f"## {title}: {layer}" if layer else f"## {title}"


def render_summary(
    changes: list[ResourceChange], violations: list[ResourceChange], layer: str | None = None
) -> str:
    by_label: dict[str, list[str]] = {}
    for change in changes:
        by_label.setdefault(change.display_action, []).append(change.address)

    lines = [heading("Terraform plan safety check", layer), ""]
    if violations:
        lines += [
            f"**Result: unsafe**: {len(violations)} resource change(s) delete, replace or forget"
            " a resource. CI does not apply such a plan; it must be applied by a person on a"
            " local machine.",
            "",
            "### Violations",
            "",
        ]
        lines += [f"- `{change.address}`: {change.display_action}" for change in violations]
        lines.append("")
    else:
        lines += ["**Result: safe**", ""]
    lines += ["| Action | Count |", "| :--- | ---: |"]
    lines += [f"| {label} | {len(addresses)} |" for label, addresses in by_label.items()]
    for label, addresses in by_label.items():
        lines += ["", f"### {label} ({len(addresses)})", ""]
        lines += [f"- `{address}`" for address in addresses]
    return "\n".join(lines) + "\n"


def pending_changes(plan: Plan) -> tuple[list[ResourceChange], list[OutputChange]]:
    """The resource and output changes that keep a plan from having no changes."""
    resources = [
        change for change in plan.resources if not set(change.actions) <= UNCHANGED_RESOURCE_ACTIONS
    ]
    outputs = [
        change for change in plan.outputs if not set(change.actions) <= UNCHANGED_OUTPUT_ACTIONS
    ]
    return resources, outputs


def render_no_changes_summary(
    resources: list[ResourceChange], outputs: list[OutputChange], layer: str | None = None
) -> str:
    lines = [heading("Terraform plan no-changes check", layer), ""]
    if not resources and not outputs:
        return "\n".join([*lines, "**Result: no changes**"]) + "\n"
    lines += [
        f"**Result: changes pending**: {len(resources)} resource change(s) and"
        f" {len(outputs)} output change(s). This layer is applied only by a person: apply"
        " this plan locally from the release PR's head, then re-run the job.",
        "",
        "### Changes",
        "",
    ]
    lines += [f"- `{change.address}`: {change.display_action}" for change in resources]
    lines += [f"- output `{change.name}`: {'+'.join(change.actions)}" for change in outputs]
    return "\n".join(lines) + "\n"


class InvalidPlanError(Exception):
    """The input cannot be judged; the message is the reason shown to the caller."""


def load_plan(path: Path) -> Plan:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise InvalidPlanError(f"cannot read {path}: {error}") from error
    try:
        plan = json.loads(text)
    except ValueError as error:
        raise InvalidPlanError(f"{path} is not valid JSON: {error}") from error
    try:
        # WHY-NOT(resource_changes): Terraform omits the key when the configuration has no
        # resources, so indexing it instead of `.get` would reject an empty plan as invalid.
        resource_changes = plan.get("resource_changes", [])
        resources = [
            ResourceChange(
                str(change["address"]), tuple(str(action) for action in change["change"]["actions"])
            )
            for change in resource_changes
        ]
        outputs = [
            OutputChange(str(name), tuple(str(action) for action in change["actions"]))
            for name, change in plan.get("output_changes", {}).items()
        ]
        return Plan(resources, outputs)
    except (AttributeError, KeyError, TypeError) as error:
        raise InvalidPlanError(
            f"{path} is not a `terraform show -json` plan: missing or malformed {error}"
        ) from error


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_json", type=Path, help="output of `terraform show -json`")
    parser.add_argument(
        "--require-no-changes",
        action="store_true",
        help="fail on any resource change other than no-op or read, and on any output change",
    )
    parser.add_argument("--label", help="layer named in the summary heading")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_:
        return int(exit_.code or 0)
    try:
        plan = load_plan(args.plan_json)
    except InvalidPlanError as error:
        print(f"plan safety check: {error}", file=sys.stderr)
        return 2

    if args.require_no_changes:
        resources, outputs = pending_changes(plan)
        print(render_no_changes_summary(resources, outputs, args.label), end="")
        return 1 if resources or outputs else 0
    violations = find_violations(plan.resources)
    print(render_summary(plan.resources, violations, args.label), end="")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
