"""Desired-state files ``serving/<task_id>.toml``: schema and one-to-one with ``tasks/`` (spec seam 4)."""

from pathlib import Path

import pytest

from shiro_mlops.core.config import settings
from shiro_mlops.tasks.deployed import deployed_tasks
from shiro_mlops.tasks.serving_state import (
    ServingState,
    ServingStateError,
    load_serving_state,
    load_serving_states,
)

SHA = "0123456789abcdef" * 4


def _write(directory: Path, task_id: str, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{task_id}.toml").write_text(text, encoding="utf-8")


def test_every_shipped_desired_state_file_follows_the_schema() -> None:
    states = load_serving_states(settings.serving_dir)

    assert states
    assert all(isinstance(state, ServingState) for state in states.values())


def test_shipped_task_configs_and_desired_state_files_name_the_same_ml_tasks() -> None:
    """Either side having an extra or missing ML task fails here (ADR-0020 §2.4)."""
    assert set(load_serving_states(settings.serving_dir)) == set(deployed_tasks())


def test_a_desired_state_reads_the_pin_and_the_auto_train_switch(tmp_path: Path) -> None:
    _write(tmp_path, "sample_task", f'pinned_model = "{SHA}"\nauto_train = false\n')
    _write(tmp_path, "other_task", "auto_train = true\n")

    states = load_serving_states(tmp_path)

    assert states == {
        "sample_task": ServingState("sample_task", pinned_model=SHA, auto_train=False),
        "other_task": ServingState("other_task", pinned_model=None, auto_train=True),
    }
    assert load_serving_state(tmp_path, "other_task") == states["other_task"]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("", "auto_train"),
        ('auto_train = "yes"\n', "auto_train"),
        (f'pinned_model = "{SHA.upper()}"\nauto_train = true\n', "pinned_model"),
        (f'pinned_model = "{SHA[:-1]}"\nauto_train = true\n', "pinned_model"),
        ("auto_train = true\nreplicas = 2\n", "replicas"),
        ("auto_train = \n", "serving/sample_task.toml"),
    ],
    ids=[
        "missing-auto-train",
        "auto-train-not-bool",
        "uppercase-sha",
        "short-sha",
        "extra-key",
        "bad-toml",
    ],
)
def test_a_desired_state_outside_the_schema_is_rejected(
    tmp_path: Path, text: str, problem: str
) -> None:
    directory = tmp_path / "serving"
    _write(directory, "sample_task", text)

    with pytest.raises(ServingStateError, match=problem):
        load_serving_state(directory, "sample_task")


def test_a_missing_desired_state_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ServingStateError, match="missing_task"):
        load_serving_state(tmp_path, "missing_task")
