"""Success signals (ADR-0021 §2.9) turned on, with CloudWatch replaced."""

from dataclasses import dataclass, field
from typing import Any

import pytest

from shiro_mlops.core import success_signals
from shiro_mlops.core.config import settings


@dataclass
class FakeCloudWatch:
    """Keeps every PutMetricData request, or fails it with ``error``; counts the clients built."""

    error: Exception | None = None
    clients_built: int = 0
    requests: list[dict[str, Any]] = field(default_factory=list)

    def build(self, *_: Any) -> "FakeCloudWatch":
        self.clients_built += 1
        return self

    def put_metric_data(self, **request: Any) -> dict[str, Any]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return {}

    @property
    def metrics_sent(self) -> list[str]:
        return [data["MetricName"] for request in self.requests for data in request["MetricData"]]


def replace_cloudwatch(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None = None
) -> FakeCloudWatch:
    """Every signal goes to the returned fake; the switch keeps its value."""
    cloudwatch = FakeCloudWatch(error)
    monkeypatch.setattr(success_signals, "cloudwatch_client", cloudwatch.build)
    return cloudwatch


def enable_signals(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None = None
) -> FakeCloudWatch:
    """The switch on in the shared settings, as on the host; signals go to the returned fake."""
    monkeypatch.setattr(settings, "SUCCESS_SIGNALS_ENABLED", True)
    return replace_cloudwatch(monkeypatch, error)
