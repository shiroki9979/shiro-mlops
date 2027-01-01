"""The Lambda handler and ``python -m shiro_mlops.raw_responses``: configuration and wiring."""

import gzip
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import botocore
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import ANY, Stubber

from shiro_mlops import __version__
from shiro_mlops.raw_responses import cli, metrics
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from shiro_mlops.raw_responses.fetch import FetchFailedError
from shiro_mlops.raw_responses.lambda_handler import (
    BUCKET_ENV,
    CODE_VERSION_ENV,
    CWA_API_KEY_PARAMETER_ENV,
    ConfigurationError,
    run,
)
from shiro_mlops.raw_responses.metrics import cloudwatch_client
from shiro_mlops.raw_responses.objects import Origin
from shiro_mlops.raw_responses.sources import load_sources
from tests.cloudwatch_fakes import FakeCloudWatch, HangingCloudWatch
from tests.raw_response_fakes import FakeClock, FakeTransport, Sleeps, ok, redirect, status
from tests.source_scan import SRC_DIR

SOURCES = load_sources()
API_KEY = "CWA-SECRET-KEY-0123"
BUCKET = "raw-responses-test"
PARAMETER = "/shiro-mlops/cwa-api-key"
ENVIRON = {BUCKET_ENV: BUCKET, CWA_API_KEY_PARAMETER_ENV: PARAMETER, CODE_VERSION_ENV: "abc1234"}
STORAGE_URL = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Forecast/F-D0047-091.xml"
FETCHED_AT = datetime(2026, 12, 28, 15, 55, 30, 123456, tzinfo=UTC)


def _client(service: str) -> Any:
    return boto3.client(
        service,
        region_name="ap-northeast-1",
        aws_access_key_id="AKIAEXAMPLEONLY",
        aws_secret_access_key="offline-test-secret",
    )


def _run(
    event: Any,
    environ: dict[str, str],
    transport: FakeTransport,
    s3: Any,
    ssm: Any,
    cloudwatch: Any = None,
) -> dict[str, Any]:
    return run(
        event,
        environ,
        s3_client=s3,
        ssm_client=ssm,
        metric_client=cloudwatch or FakeCloudWatch(),
        transport=transport,
        clock=transport.clock,
        sleep=Sleeps(),
    )


def test_a_taipower_run_writes_to_the_bucket_and_never_calls_ssm() -> None:
    s3, ssm = _client("s3"), _client("ssm")
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])
    with Stubber(s3) as s3_stub, Stubber(ssm) as ssm_stub:
        s3_stub.add_response(
            "put_object",
            {},
            {
                "Bucket": BUCKET,
                "Key": "source=taipower_supply_demand/date=2026-12-28/20261228T155530.123456Z.json.gz",
                "Body": ANY,
                "Metadata": ANY,
                "ContentType": "application/gzip",
                "IfNoneMatch": "*",
            },
        )

        result = _run({"source": "taipower_supply_demand"}, ENVIRON, transport, s3, ssm)

        s3_stub.assert_no_pending_responses()
        ssm_stub.assert_no_pending_responses()
    assert result == {
        "source": "taipower_supply_demand",
        "keys": ["source=taipower_supply_demand/date=2026-12-28/20261228T155530.123456Z.json.gz"],
    }
    assert transport.calls[0].params == {}


def test_a_cwa_run_reads_the_key_from_ssm_and_records_a_cloud_fetch() -> None:
    s3, ssm = _client("s3"), _client("ssm")
    source = SOURCES["cwa_forecast_f_d0047_091"]
    transport = FakeTransport(FakeClock(FETCHED_AT), [redirect(STORAGE_URL), ok(b"<a/>")])
    written: dict[str, Any] = {}
    with Stubber(s3) as s3_stub, Stubber(ssm) as ssm_stub:
        ssm_stub.add_response(
            "get_parameter",
            {"Parameter": {"Name": PARAMETER, "Type": "SecureString", "Value": API_KEY}},
            {"Name": PARAMETER, "WithDecryption": True},
        )
        s3_stub.add_response("put_object", {}, None)
        s3.meta.events.register(
            "before-parameter-build.s3.PutObject",
            lambda params, **_: written.update(params),
        )

        _run({"source": source.id}, ENVIRON, transport, s3, ssm)

    assert transport.calls[0].params == {"Authorization": API_KEY}
    assert transport.calls[1].params == {}
    assert written["Metadata"]["origin"] == Origin.CLOUD_FETCH.value
    assert written["Metadata"]["code-version"] == "abc1234"
    assert written["Metadata"]["source-url"] == source.url
    assert gzip.decompress(written["Body"]) == b"<a/>"


def test_a_successful_run_sends_one_data_point_at_the_fetch_time() -> None:
    s3, cloudwatch = _client("s3"), _client("cloudwatch")
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])
    with Stubber(s3) as s3_stub, Stubber(cloudwatch) as cloudwatch_stub:
        s3_stub.add_response("put_object", {}, None)
        cloudwatch_stub.add_response(
            "put_metric_data",
            {},
            {
                "Namespace": "ShiroMlops/CloudFetch",
                "MetricData": [
                    {
                        "MetricName": "FetchSucceeded",
                        "Dimensions": [{"Name": "Source", "Value": "taipower_supply_demand"}],
                        "Timestamp": FETCHED_AT,
                        "Value": 1.0,
                    }
                ],
            },
        )

        _run(
            {"source": "taipower_supply_demand"},
            ENVIRON,
            transport,
            s3,
            _client("ssm"),
            cloudwatch,
        )

        cloudwatch_stub.assert_no_pending_responses()


def test_only_the_response_that_passes_the_format_check_is_reported() -> None:
    """A maintenance page and an error come first; both are retried and neither is reported."""
    s3, cloudwatch = _client("s3"), FakeCloudWatch()
    transport = FakeTransport(
        FakeClock(FETCHED_AT), [ok(b"<html>"), status(503), ok(b"{}")], timedelta(seconds=7)
    )
    with Stubber(s3) as s3_stub:
        s3_stub.add_response("put_object", {}, None)
        s3_stub.add_response("put_object", {}, None)

        _run(
            {"source": "taipower_supply_demand"}, ENVIRON, transport, s3, _client("ssm"), cloudwatch
        )

    (request,) = cloudwatch.requests
    (data_point,) = request["MetricData"]
    assert data_point["Timestamp"] == FETCHED_AT + timedelta(seconds=21)


@pytest.mark.parametrize(
    ("replies", "saved"),
    [
        ([ok(b"<html>")] * 4, 4),
        ([status(503)] * 4, 0),
        ([TimeoutError()] * 4, 0),
        ([ConnectionResetError()] * 4, 0),
    ],
    ids=["format-mismatch", "http-503", "timeout", "connection-error"],
)
def test_a_run_without_a_well_formed_response_reports_nothing(
    replies: list[Any], saved: int
) -> None:
    s3, cloudwatch = _client("s3"), FakeCloudWatch()
    transport = FakeTransport(FakeClock(FETCHED_AT), replies, timedelta(seconds=1))
    with Stubber(s3) as s3_stub:
        for _ in range(saved):
            s3_stub.add_response("put_object", {}, None)

        with pytest.raises(FetchFailedError):
            _run(
                {"source": "taipower_supply_demand"},
                ENVIRON,
                transport,
                s3,
                _client("ssm"),
                cloudwatch,
            )

    assert cloudwatch.requests == []


def test_a_response_that_could_not_be_written_reports_nothing() -> None:
    s3, cloudwatch = _client("s3"), FakeCloudWatch()
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])
    with Stubber(s3) as s3_stub:
        s3_stub.add_client_error("put_object", "AccessDenied", http_status_code=403)

        with pytest.raises(ClientError):
            _run(
                {"source": "taipower_supply_demand"},
                ENVIRON,
                transport,
                s3,
                _client("ssm"),
                cloudwatch,
            )

    assert cloudwatch.requests == []


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutMetricData"),
        EndpointConnectionError(endpoint_url="https://monitoring.ap-northeast-1.amazonaws.com"),
        TimeoutError(),
    ],
    ids=["denied", "unreachable", "timeout"],
)
def test_a_run_still_succeeds_with_one_warning_when_the_data_point_is_not_sent(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    s3, ssm = _client("s3"), _client("ssm")
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b'{"response": "content"}')])
    with Stubber(s3) as s3_stub, Stubber(ssm) as ssm_stub:
        ssm_stub.add_response(
            "get_parameter",
            {"Parameter": {"Name": PARAMETER, "Type": "SecureString", "Value": API_KEY}},
            {"Name": PARAMETER, "WithDecryption": True},
        )
        s3_stub.add_response("put_object", {}, None)

        result = _run(
            {"source": "cwa_observation"}, ENVIRON, transport, s3, ssm, FakeCloudWatch(error)
        )

    assert len(result["keys"]) == 1
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "cwa_observation" in warning
    assert API_KEY not in warning
    assert "content" not in warning


def _run_reporting_to(cloudwatch: Any) -> dict[str, Any]:
    s3 = _client("s3")
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])
    with Stubber(s3) as s3_stub:
        s3_stub.add_response("put_object", {}, None)
        return _run(
            {"source": "taipower_supply_demand"}, ENVIRON, transport, s3, _client("ssm"), cloudwatch
        )


def test_a_run_leaves_a_hanging_report_behind_at_the_time_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Waiting on could run into the Lambda's timeout, and the source would be fetched again."""
    monkeypatch.setattr(metrics, "TIME_LIMIT_SECONDS", 0.01)
    cloudwatch = HangingCloudWatch()
    try:
        result = _run_reporting_to(cloudwatch)
    finally:
        cloudwatch.released.set()

    assert len(result["keys"]) == 1
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "taipower_supply_demand saved, but its success metric was not sent within 0.01 seconds"
    ]


def test_a_run_that_cannot_start_a_thread_still_succeeds_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def no_thread_left(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread_left)

    result = _run_reporting_to(FakeCloudWatch())

    assert len(result["keys"]) == 1
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "taipower_supply_demand saved, but its success metric was not sent: RuntimeError"
    ]


def test_a_data_point_is_sent_once_and_waited_for_ten_seconds_at_most(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's own timeouts cover one attempt at one address, within the limit on the call."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    config = cloudwatch_client().meta.config

    assert config.retries["total_max_attempts"] == 1
    assert config.connect_timeout + config.read_timeout < metrics.TIME_LIMIT_SECONDS == 10


@pytest.mark.parametrize("missing", [BUCKET_ENV, CWA_API_KEY_PARAMETER_ENV, CODE_VERSION_ENV])
def test_a_missing_environment_variable_is_named_before_anything_runs(missing: str) -> None:
    environ = {name: value for name, value in ENVIRON.items() if name != missing}
    transport = FakeTransport(FakeClock(FETCHED_AT), [])

    with pytest.raises(ConfigurationError, match=missing) as caught:
        _run(
            {"source": "taipower_supply_demand"}, environ, transport, _client("s3"), _client("ssm")
        )

    assert transport.calls == []
    assert all(value not in str(caught.value) for value in ENVIRON.values())


@pytest.mark.parametrize(
    "event",
    [{}, {"source": "taipower_daily_peak"}, {"source": 3}, None, "taipower_supply_demand"],
)
def test_an_event_without_a_listed_source_is_rejected(event: Any) -> None:
    transport = FakeTransport(FakeClock(FETCHED_AT), [])

    with pytest.raises(ConfigurationError, match="source"):
        _run(event, ENVIRON, transport, _client("s3"), _client("ssm"))

    assert transport.calls == []


def test_an_empty_cwa_key_parameter_fails_without_requesting(tmp_path: Path) -> None:
    s3, ssm = _client("s3"), _client("ssm")
    transport = FakeTransport(FakeClock(FETCHED_AT), [])
    with Stubber(ssm) as ssm_stub:
        ssm_stub.add_response(
            "get_parameter",
            {"Parameter": {"Name": PARAMETER, "Type": "SecureString", "Value": ""}},
            {"Name": PARAMETER, "WithDecryption": True},
        )

        with pytest.raises(ConfigurationError, match=PARAMETER):
            _run({"source": "cwa_observation"}, ENVIRON, transport, s3, ssm)

    assert transport.calls == []


@pytest.mark.parametrize("source_id", sorted(SOURCES))
def test_the_module_entry_point_writes_any_source_into_the_directory(
    tmp_path: Path, source_id: str, capsys: pytest.CaptureFixture[str]
) -> None:
    source = SOURCES[source_id]
    body = {"json": b"{}", "csv": b"a,b\n1,2\n", "xml": b"<a/>"}[source.format.value]
    replies = [redirect(STORAGE_URL), ok(body)] if source.redirect_host else [ok(body)]
    transport = FakeTransport(FakeClock(FETCHED_AT), replies, timedelta(seconds=1))

    exit_code = cli.main(
        ["--source", source_id, "--output-dir", str(tmp_path)],
        environ={"CWA_API_KEY": API_KEY},
        transport=transport,
        clock=transport.clock,
        sleep=Sleeps(),
    )

    assert exit_code == 0
    (key,) = capsys.readouterr().out.split()
    assert gzip.decompress((tmp_path / key).read_bytes()) == body
    metadata = LocalDirectoryDestination(tmp_path).read_metadata(key)
    assert (metadata.origin, metadata.code_version) == (Origin.LOCAL_FETCH, __version__)
    assert transport.calls[0].params == (
        {"Authorization": API_KEY} if source.requires_cwa_api_key else {}
    )


def test_the_module_entry_point_reports_no_metric_and_needs_no_aws_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_client(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the local entry point must not build an AWS client")

    monkeypatch.setattr(boto3, "client", no_client)
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])

    exit_code = cli.main(
        ["--source", "taipower_supply_demand", "--output-dir", str(tmp_path)],
        environ={},
        transport=transport,
        clock=transport.clock,
        sleep=Sleeps(),
    )

    assert exit_code == 0


def test_the_module_entry_point_needs_cwa_api_key_only_for_cwa_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = FakeTransport(FakeClock(FETCHED_AT), [ok(b"{}")])

    with pytest.raises(SystemExit) as caught:
        cli.main(
            ["--source", "cwa_observation", "--output-dir", str(tmp_path)],
            environ={},
            transport=transport,
            clock=transport.clock,
            sleep=Sleeps(),
        )

    assert caught.value.code == 2
    assert "CWA_API_KEY" in capsys.readouterr().err
    assert transport.calls == []
    assert (
        cli.main(
            ["--source", "taipower_supply_demand", "--output-dir", str(tmp_path)],
            environ={},
            transport=transport,
            clock=transport.clock,
            sleep=Sleeps(),
        )
        == 0
    )


def test_the_module_entry_point_exits_non_zero_when_every_attempt_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = FakeTransport(FakeClock(FETCHED_AT), [TimeoutError()] * 4)

    exit_code = cli.main(
        ["--source", "taipower_supply_demand", "--output-dir", str(tmp_path)],
        environ={},
        transport=transport,
        clock=transport.clock,
        sleep=Sleeps(),
    )

    assert exit_code == 1
    assert "taipower_supply_demand" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "the following arguments are required: --source, --output-dir"),
        (["--source", "cwa_observation"], "cwa_observation needs the CWA_API_KEY"),
    ],
    ids=["no-arguments", "cwa-source-without-key"],
)
def test_python_dash_m_runs_the_module_entry_point(
    tmp_path: Path, arguments: list[str], message: str
) -> None:
    """Both paths stop before any request, so the run needs no network."""
    environ = {name: value for name, value in os.environ.items() if name != "CWA_API_KEY"}
    output_dir = tmp_path / "out"
    if arguments:
        arguments = [*arguments, "--output-dir", str(output_dir)]

    completed = subprocess.run(
        [sys.executable, "-m", "shiro_mlops.raw_responses", *arguments],
        capture_output=True,
        text=True,
        cwd=SRC_DIR,
        env=environ,
        timeout=60,
    )

    assert completed.returncode == 2
    assert completed.stderr.startswith("usage: python -m shiro_mlops.raw_responses")
    assert message in completed.stderr
    assert not output_dir.exists()


def test_a_cold_start_logs_the_runtime_boto3_and_botocore_versions() -> None:
    """The Lambda runtime bundles its own SDK; conditional writes need botocore 1.35 or later."""
    script = (
        "import logging\n"
        "logging.basicConfig(level=logging.WARNING, format='%(name)s %(message)s')\n"
        "import shiro_mlops.raw_responses.lambda_handler\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, cwd=SRC_DIR
    )

    assert completed.stderr.splitlines() == [
        f"shiro_mlops.raw_responses.lambda_handler boto3 {boto3.__version__}, "
        f"botocore {botocore.__version__}"
    ]
