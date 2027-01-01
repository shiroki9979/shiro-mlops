"""Task ready bodies field by field: each readiness state with the desired and serving SHA-256."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.runner import InputsUnavailable, Ready
from shiro_mlops.service.api import create_app
from shiro_mlops.service.served_tasks import (
    Failed,
    LoadFailed,
    ReadinessState,
    ServedReadiness,
    Untrained,
)

TASK = DYNAMIC_HORIZON_FORECAST
DESIRED = "d" * 64
SERVING = "s" * 64


class _Served:
    def __init__(self, report: ServedReadiness) -> None:
        self._report = report

    def readiness_report(self, task_id: str) -> ServedReadiness:
        assert task_id == TASK
        return self._report

    def task(self, task_id: str) -> TaskDefinition:
        assert task_id == TASK
        return deployed_task(task_id)


def _body(state: ReadinessState, **shas: Any) -> tuple[int, dict[str, Any]]:
    report = ServedReadiness(state, serving_sha256=SERVING, desired_sha256=DESIRED, **shas)
    response = TestClient(create_app(served_tasks=_Served(report))).get(  # type: ignore[arg-type]
        f"/tasks/{TASK}/ready"
    )
    return response.status_code, response.json()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (
            Ready(ForecastMode.DEGRADED),
            (200, {"status": "ready", "mode": "degraded", "model_loaded": True, "reason": None}),
        ),
        (
            Untrained(),
            (
                503,
                {
                    "status": "not_ready",
                    "mode": None,
                    "model_loaded": False,
                    "reason": Untrained.reason,
                },
            ),
        ),
        (
            LoadFailed("broken"),
            (503, {"status": "not_ready", "mode": None, "model_loaded": False, "reason": "broken"}),
        ),
        (
            InputsUnavailable("no weather"),
            (
                503,
                {"status": "not_ready", "mode": None, "model_loaded": True, "reason": "no weather"},
            ),
        ),
        (
            Failed("boom"),
            (503, {"status": "not_ready", "mode": None, "model_loaded": True, "reason": "boom"}),
        ),
    ],
)
def test_each_readiness_state_answers_its_status_and_body(
    state: ReadinessState, expected: tuple[int, dict[str, Any]]
) -> None:
    status_code, fields = expected

    assert _body(state, desired_error="ServingStateError: bad") == (
        status_code,
        {
            **fields,
            "desired_sha": DESIRED,
            "desired_error": "ServingStateError: bad",
            "serving_sha": SERVING,
        },
    )
