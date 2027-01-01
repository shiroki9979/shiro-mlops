"""Success signals (ADR-0021 §2.9) turned on, with CloudWatch replaced."""

import pytest

from shiro_mlops.core import success_signals
from shiro_mlops.core.config import settings
from tests.cloudwatch_fakes import FakeCloudWatch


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
