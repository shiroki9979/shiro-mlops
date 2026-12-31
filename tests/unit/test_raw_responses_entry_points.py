"""The Lambda handler and ``python -m shiro_mlops.raw_responses``: configuration and wiring."""

import gzip
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import botocore
import pytest
from botocore.stub import ANY, Stubber

from shiro_mlops import __version__
from shiro_mlops.raw_responses import cli
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from shiro_mlops.raw_responses.lambda_handler import (
    BUCKET_ENV,
    CODE_VERSION_ENV,
    CWA_API_KEY_PARAMETER_ENV,
    ConfigurationError,
    run,
)
from shiro_mlops.raw_responses.objects import Origin
from shiro_mlops.raw_responses.sources import load_sources
from tests.raw_response_fakes import FakeClock, FakeTransport, Sleeps, ok, redirect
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
) -> dict[str, Any]:
    return run(
        event,
        environ,
        s3_client=s3,
        ssm_client=ssm,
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
