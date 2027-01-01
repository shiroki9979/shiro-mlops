"""CloudWatch replaced, for the cloud fetch's metric and the on-prem host's signals alike.

It loads nothing of the platform: the cloud fetch's tests also run with only boto3 installed.
"""

import threading
from dataclasses import dataclass, field
from typing import Any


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


class HangingCloudWatch:
    """Answers only once released, as when a name cannot be resolved."""

    def __init__(self) -> None:
        self.released = threading.Event()

    def put_metric_data(self, **_: Any) -> None:
        self.released.wait()
