"""The smoke check compares the model the API reports serving with the newest activation."""

import io
from collections.abc import Mapping
from datetime import datetime
from email.message import Message
from typing import Any

import pytest
from dagster import DagsterInstance

from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.smoke_check import (
    CheckResult,
    CheckStatus,
    Deployment,
    check_serving_models,
)
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task

TASK = DYNAMIC_HORIZON_FORECAST
OLD, NEW = "a" * 64, "b" * 64
NOW = datetime(2026, 12, 2, 10, 0)


def _activate(repository: TimeSeriesRepository, sha256: str) -> RecordedActivation:
    return ActivationStore(repository.engine).append(
        Activation(
            task_id=TASK,
            model_sha256=sha256,
            provenance=Provenance.PLATFORM,
            basis=ActivationBasis.GRANDFATHERED,
            basis_record_id=None,
            platform_commit=None,
            activated_at=NOW,
        )
    )


def _check(repository: TimeSeriesRepository, serving_sha: str | None) -> CheckResult:
    def readiness(task_id: str) -> Mapping[str, Any]:
        assert task_id == TASK
        return {"status": "not_ready", "serving_sha": serving_sha}

    deployment = Deployment(defs, repository, DagsterInstance.ephemeral(), NOW)
    (result,) = check_serving_models(deployment, {TASK: deployed_task(TASK)}, readiness=readiness)
    assert result.name == f"{TASK} serving model"
    return result


def test_the_api_serving_the_newest_activation_passes(test_repo: TimeSeriesRepository) -> None:
    recorded = _activate(test_repo, NEW)

    result = _check(test_repo, NEW)

    assert result.status is CheckStatus.PASS
    assert result.detail == f"the API serves {NEW}, as activation {recorded.id} names"


def test_a_task_without_an_activation_waits(test_repo: TimeSeriesRepository) -> None:
    result = _check(test_repo, None)

    assert result.status is CheckStatus.WAIT
    assert result.detail == "no activation yet, and the API serves no model"


def test_an_activation_the_api_has_not_tried_yet_waits(test_repo: TimeSeriesRepository) -> None:
    _activate(test_repo, OLD)
    recorded = _activate(test_repo, NEW)

    result = _check(test_repo, OLD)

    assert result.status is CheckStatus.WAIT
    assert result.detail == (
        f"the API serves {OLD}; activation {recorded.id} names {NEW}, "
        "which the API has not tried to load yet"
    )


def test_an_activation_the_api_failed_to_load_fails_with_its_reason(
    test_repo: TimeSeriesRepository,
) -> None:
    _activate(test_repo, OLD)
    recorded = _activate(test_repo, NEW)
    ModelLoadStore(test_repo.engine).record(
        TASK, NEW, activation_id=recorded.id, reason="not servable: servability-load-failed"
    )

    result = _check(test_repo, OLD)

    assert result.status is CheckStatus.FAIL
    assert result.detail == (
        f"the API serves {OLD}; activation {recorded.id} names {NEW}, "
        "which failed to load: not servable: servability-load-failed"
    )


def test_an_unreachable_api_fails(test_repo: TimeSeriesRepository) -> None:
    def refused(_task_id: str) -> Mapping[str, Any]:
        raise ConnectionRefusedError("Connection refused")

    deployment = Deployment(defs, test_repo, DagsterInstance.ephemeral(), NOW)

    (result,) = check_serving_models(deployment, {TASK: deployed_task(TASK)}, readiness=refused)

    assert result.status is CheckStatus.FAIL
    assert result.detail == (
        "Cannot compare the API's serving model with the newest activation: "
        "ConnectionRefusedError: Connection refused"
    )


@pytest.mark.parametrize("status", [200, 503])
def test_readiness_is_read_from_both_ready_and_not_ready_answers(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/ready`` answers 503 while inputs are missing; the body still names the serving model."""
    from shiro_mlops.pipelines import smoke_check

    calls = []

    class _Response:
        def __init__(self) -> None:
            self.status = status

        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"serving_sha": null}'

    def urlopen(url: str, timeout: float) -> _Response:
        calls.append((url, timeout))
        if status == 503:
            body = io.BytesIO(b'{"serving_sha": null}')
            raise smoke_check.HTTPError(url, 503, "Service Unavailable", Message(), body)
        return _Response()

    monkeypatch.setattr(smoke_check, "urlopen", urlopen)

    body = smoke_check.api_task_readiness("http://api:8000")(TASK)

    assert body == {"serving_sha": None}
    assert calls == [(f"http://api:8000/tasks/{TASK}/ready", smoke_check.API_TIMEOUT_SECONDS)]
