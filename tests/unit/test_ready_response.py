"""``/ready`` bodies field by field: each readiness state with the desired and serving SHA-256."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.responses import JSONResponse

from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.service.api import ReadyResponse, _readiness
from shiro_mlops.service.served_tasks import (
    Failed,
    LoadFailed,
    ReadinessState,
    ServedReadiness,
    Untrained,
)
from shiro_mlops.tasks.runner import InputsUnavailable, Ready

TASK = "sample_task"
DESIRED = "d" * 64
SERVING = "s" * 64


class _Served:
    def __init__(self, report: ServedReadiness) -> None:
        self._report = report

    def readiness_report(self, task_id: str) -> ServedReadiness:
        assert task_id == TASK
        return self._report


def _body(state: ReadinessState, **shas: Any) -> tuple[int, dict[str, Any]]:
    report = ServedReadiness(state, serving_sha256=SERVING, desired_sha256=DESIRED, **shas)
    response = _readiness(_Served(report), TASK)  # type: ignore[arg-type]
    if isinstance(response, ReadyResponse):
        return 200, response.model_dump(mode="json")
    assert isinstance(response, JSONResponse)
    return response.status_code, json.loads(bytes(response.body))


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
