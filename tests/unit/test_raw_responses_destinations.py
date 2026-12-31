"""Write-once destinations: a local directory and S3 behave the same to the caller."""

import gzip
import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from shiro_mlops.raw_responses.destinations import (
    METADATA_SUFFIX,
    LocalDirectoryDestination,
    ObjectExistsError,
)
from shiro_mlops.raw_responses.objects import (
    FormatCheck,
    Origin,
    Provenance,
    RawResponseObject,
    build_object,
)
from shiro_mlops.raw_responses.s3 import S3Destination
from shiro_mlops.raw_responses.sources import load_sources

BUCKET = "raw-responses-test"
SOURCE = load_sources()["taipower_supply_demand"]
FETCHED_AT = datetime(2026, 12, 28, 15, 55, 30, 123456, tzinfo=UTC)
RAW = b'{"records": [1, 2, 3]}'


def _object(raw: bytes = RAW) -> RawResponseObject:
    return build_object(
        SOURCE, FETCHED_AT, raw, FormatCheck.MATCH, Provenance(Origin.LOCAL_FETCH, "0.4.0")
    )


def test_local_object_decompresses_to_the_source_bytes_and_matches_its_digest(
    tmp_path: Path,
) -> None:
    built = _object()

    LocalDirectoryDestination(tmp_path).put(built)

    stored = (tmp_path / built.key).read_bytes()
    assert gzip.decompress(stored) == RAW
    metadata = LocalDirectoryDestination(tmp_path).read_metadata(built.key)
    assert metadata == built.metadata
    assert metadata.content_sha256 == hashlib.sha256(gzip.decompress(stored)).hexdigest()


def test_local_metadata_sits_beside_the_object_with_the_s3_field_names(tmp_path: Path) -> None:
    built = _object()

    LocalDirectoryDestination(tmp_path).put(built)

    sidecar = tmp_path / f"{built.key}{METADATA_SUFFIX}"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == built.metadata.to_mapping()


def test_local_write_to_an_existing_key_fails_and_keeps_the_first_object(tmp_path: Path) -> None:
    destination = LocalDirectoryDestination(tmp_path)
    first = _object()
    destination.put(first)

    with pytest.raises(ObjectExistsError, match=first.key):
        destination.put(_object(b'{"records": "second"}'))

    assert gzip.decompress((tmp_path / first.key).read_bytes()) == RAW
    assert destination.read_metadata(first.key) == first.metadata


def test_local_write_leaves_no_temporary_files(tmp_path: Path) -> None:
    built = _object()

    LocalDirectoryDestination(tmp_path).put(built)

    names = sorted(path.name for path in (tmp_path / built.key).parent.iterdir())
    assert names == [Path(built.key).name, f"{Path(built.key).name}{METADATA_SUFFIX}"]


def test_local_keys_cannot_escape_the_directory(tmp_path: Path) -> None:
    built = _object()
    escaping = RawResponseObject(key="../outside.json.gz", body=built.body, metadata=built.metadata)

    with pytest.raises(ValueError):
        LocalDirectoryDestination(tmp_path / "root").put(escaping)


def _stubbed_s3() -> tuple[S3Destination, Stubber]:
    client = boto3.client(
        "s3",
        region_name="ap-northeast-1",
        aws_access_key_id="AKIAEXAMPLEONLY",
        aws_secret_access_key="offline-test-secret",
    )
    return S3Destination(client, BUCKET), Stubber(client)


def _expected_put(built: RawResponseObject) -> dict[str, object]:
    return {
        "Bucket": BUCKET,
        "Key": built.key,
        "Body": built.body,
        "Metadata": built.metadata.to_mapping(),
        "ContentType": "application/gzip",
        "IfNoneMatch": "*",
    }


def test_s3_write_is_conditional_on_the_key_not_existing() -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_response("put_object", {}, _expected_put(built))

    with stubber:
        destination.put(built)

    stubber.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("code", "status"), [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409)]
)
def test_s3_write_to_an_existing_key_raises_the_same_error_as_local(code: str, status: int) -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_client_error(
        "put_object",
        service_error_code=code,
        http_status_code=status,
        expected_params=_expected_put(built),
    )

    with stubber, pytest.raises(ObjectExistsError, match=built.key):
        destination.put(built)


def test_s3_precondition_failure_on_a_resent_request_is_this_runs_own_write(
    caplog: pytest.LogCaptureFixture,
) -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_client_error(
        "put_object",
        service_error_code="PreconditionFailed",
        http_status_code=412,
        expected_params=_expected_put(built),
        response_meta={"RetryAttempts": 1},
    )
    caplog.set_level(logging.INFO)

    with stubber:
        destination.put(built)

    stubber.assert_no_pending_responses()
    messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert len(messages) == 1
    assert built.key in messages[0]


def test_s3_precondition_failure_on_the_first_send_raises_the_existing_key_error() -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_client_error(
        "put_object",
        service_error_code="PreconditionFailed",
        http_status_code=412,
        expected_params=_expected_put(built),
        response_meta={"RetryAttempts": 0},
    )

    with stubber, pytest.raises(ObjectExistsError, match=built.key):
        destination.put(built)


def test_s3_conflict_on_a_resent_request_still_raises_the_existing_key_error() -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_client_error(
        "put_object",
        service_error_code="ConditionalRequestConflict",
        http_status_code=409,
        expected_params=_expected_put(built),
        response_meta={"RetryAttempts": 1},
    )

    with stubber, pytest.raises(ObjectExistsError, match=built.key):
        destination.put(built)


def test_s3_write_failures_other_than_an_existing_key_propagate() -> None:
    destination, stubber = _stubbed_s3()
    built = _object()
    stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)

    with stubber, pytest.raises(Exception) as caught:
        destination.put(built)

    assert not isinstance(caught.value, ObjectExistsError)
