"""Uploading a backfill: every check before the first write, and no object written twice."""

import gzip
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import ANY, Stubber
from sqlalchemy.engine import Engine

from shiro_mlops.core.read_only import read_only
from shiro_mlops.raw_backfill.targets import Target, TargetError, directory_target, s3_target
from shiro_mlops.raw_backfill.upload import (
    AuditNotPassedError,
    ConflictingObjectsError,
    UploadReport,
    upload,
)
from shiro_mlops.raw_responses.destinations import (
    METADATA_SUFFIX,
    Destination,
    LocalDirectoryDestination,
)
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.backfill_rows import BROKEN_ROWS, execute, ingest, ingest_history
from tests.raw_import_objects import SOURCES, T0, forecasts
from tests.scenarios.raw_backfill import rebuilt

BUCKET = "raw-responses-test"
SETTLED_KEYS = (
    "source=taipower_supply_demand/date=2026-12-20/20261220T011005.000000Z.json.gz",
    "source=taipower_supply_demand/date=2026-12-20/20261220T010005.000000Z.json.gz",
    "source=taipower_regional_supply_demand/date=2026-12-20/20261220T011005.000000Z.csv.gz",
    "source=taipower_regional_supply_demand/date=2026-12-20/20261220T010005.000000Z.csv.gz",
    "source=taipower_unit_generation/date=2026-12-20/20261220T011005.000000Z.json.gz",
    "source=taipower_unit_generation/date=2026-12-20/20261220T010005.000000Z.json.gz",
    "source=cwa_observation/date=2026-12-20/20261220T010006.250000Z.json.gz",
    "source=cwa_observation/date=2026-12-20/20261220T020005.000000Z.json.gz",
    "source=cwa_forecast_f_d0047_089/date=2026-12-20/20261220T010005.000000Z.xml.gz",
)
"""The objects of ``ingest_history`` in the order they are written, without the versions below."""
LATEST_VERSION_KEYS = (
    "source=cwa_forecast_f_d0047_089/date=2026-12-20/20261220T020105.000000Z.xml.gz",
    "source=cwa_forecast_f_d0047_091/date=2026-12-20/20261220T010005.000000Z.xml.gz",
)
HISTORY_OBJECTS = 11
LATEST_VERSIONS = 2


def _upload(engine: Engine, target: Target, **options: Any) -> UploadReport:
    with read_only(engine) as conn:
        return upload(conn, target, **options)


def _files(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _keys(directory: Path) -> set[str]:
    return {name for name in _files(directory) if not name.endswith(METADATA_SUFFIX)}


@pytest.fixture
def history(sqlite_engine: Engine) -> Engine:
    ingest_history(sqlite_engine)
    return sqlite_engine


def test_the_version_each_dataset_fetched_last_is_left_out_unless_asked_for(
    history: Engine, tmp_path: Path
) -> None:
    first = _upload(history, directory_target(tmp_path))

    assert first == UploadReport(
        written=HISTORY_OBJECTS - LATEST_VERSIONS, skipped=0, excluded=LATEST_VERSIONS
    )
    assert _keys(tmp_path) == set(SETTLED_KEYS)

    second = _upload(history, directory_target(tmp_path), include_refetched_forecasts=True)

    assert second == UploadReport(
        written=LATEST_VERSIONS, skipped=HISTORY_OBJECTS - LATEST_VERSIONS, excluded=0
    )
    assert _keys(tmp_path) == {*SETTLED_KEYS, *LATEST_VERSION_KEYS}


def test_the_version_fetched_last_is_not_the_one_issued_last(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    """``fetched_at`` says what the hourly run still fetches, whatever the version's issue time."""
    earlier_issue = forecasts(T0 + timedelta(hours=1), {"63000000": "20"})
    later_issue = forecasts(T0, {"63000000": "21"}, issued="2026-12-20T11:00:00+08:00")
    ingest(sqlite_engine, later_issue, earlier_issue)

    _upload(sqlite_engine, directory_target(tmp_path))

    assert _keys(tmp_path) == {later_issue.key}


def test_uploading_again_writes_nothing(history: Engine, tmp_path: Path) -> None:
    _upload(history, directory_target(tmp_path))
    before = _files(tmp_path)

    report = _upload(history, directory_target(tmp_path))

    assert (report.written, report.skipped) == (0, HISTORY_OBJECTS - LATEST_VERSIONS)
    assert _files(tmp_path) == before


@pytest.mark.parametrize("name", BROKEN_ROWS)
def test_any_problem_stops_the_upload_before_it_writes(
    name: str, history: Engine, tmp_path: Path
) -> None:
    execute(history, BROKEN_ROWS[name].statement)

    with pytest.raises(AuditNotPassedError) as raised:
        _upload(history, directory_target(tmp_path / "raw"))

    assert BROKEN_ROWS[name].row in [problem.row for problem in raised.value.audit.problems]
    assert not (tmp_path / "raw").exists()


def test_different_content_at_any_key_stops_the_upload_before_it_writes(
    history: Engine, tmp_path: Path
) -> None:
    taken = _other_content(rebuilt(history)[-LATEST_VERSIONS].obj)
    LocalDirectoryDestination(tmp_path).put(taken)
    before = _files(tmp_path)

    with pytest.raises(ConflictingObjectsError) as raised:
        _upload(history, directory_target(tmp_path), include_refetched_forecasts=True)

    assert raised.value.keys == (taken.key,)
    assert _files(tmp_path) == before


def _other_content(obj: RawResponseObject) -> RawResponseObject:
    return replace(
        obj,
        body=gzip.compress(b"other", mtime=0),
        metadata=replace(obj.metadata, content_sha256="0" * 64),
    )


@dataclass
class _Overtaken:
    """Another upload writes ``rival`` after the checks and just before this one's first write."""

    destination: Destination
    rival: RawResponseObject | None

    def put(self, obj: RawResponseObject) -> None:
        if self.rival is not None:
            rival, self.rival = self.rival, None
            self.destination.put(rival)
        self.destination.put(obj)


def _overtaken_target(directory: Path, rival: RawResponseObject) -> Target:
    target = directory_target(directory)
    return replace(target, destination=_Overtaken(target.destination, rival))


def test_a_key_taken_meanwhile_by_the_same_content_is_skipped(
    history: Engine, tmp_path: Path
) -> None:
    rival = rebuilt(history)[3].obj

    report = _upload(history, _overtaken_target(tmp_path, rival))

    assert (report.written, report.skipped) == (HISTORY_OBJECTS - LATEST_VERSIONS - 1, 1)


def test_a_key_taken_meanwhile_by_other_content_stops_the_upload(
    history: Engine, tmp_path: Path
) -> None:
    rival = _other_content(rebuilt(history)[3].obj)

    with pytest.raises(ConflictingObjectsError) as raised:
        _upload(history, _overtaken_target(tmp_path, rival))

    assert raised.value.keys == (rival.key,)
    assert gzip.decompress((tmp_path / rival.key).read_bytes()) == b"other"


def test_metadata_left_without_its_object_stops_the_upload_at_its_key(
    history: Engine, tmp_path: Path
) -> None:
    """What a local write leaves when it ends between its two files; a person removes it."""
    interrupted = rebuilt(history)[2].obj
    LocalDirectoryDestination(tmp_path).put(interrupted)
    (tmp_path / interrupted.key).unlink()

    with pytest.raises(TargetError) as raised:
        _upload(history, directory_target(tmp_path))

    leftover = tmp_path / f"{SETTLED_KEYS[2]}.metadata.json"
    assert str(raised.value) == (
        f"cannot write {SETTLED_KEYS[2]}: its metadata file was left without the object; "
        f"remove {leftover} before running again"
    )
    assert _keys(tmp_path) == set(SETTLED_KEYS[:2])
    assert leftover.exists()


@pytest.fixture
def s3() -> Iterator[tuple[Target, Stubber]]:
    client = boto3.client(
        "s3",
        region_name="ap-northeast-1",
        aws_access_key_id="AKIAEXAMPLEONLY",
        aws_secret_access_key="offline-test-secret",
    )
    with Stubber(client) as stubber:
        yield s3_target(client, BUCKET), stubber


def _expect_listings(stubber: Stubber, objects: list[RawResponseObject]) -> None:
    for source_id in SOURCES:
        prefix = f"source={source_id}/"
        contents = [
            {"Key": obj.key, "ETag": '"etag"', "Size": len(obj.body)}
            for obj in objects
            if obj.key.startswith(prefix)
        ]
        stubber.add_response(
            "list_objects_v2",
            {"Contents": contents, "IsTruncated": False},
            {"Bucket": BUCKET, "Prefix": prefix},
        )


def _expect_head(stubber: Stubber, obj: RawResponseObject) -> None:
    stubber.add_response(
        "head_object", {"Metadata": obj.metadata.to_mapping()}, {"Bucket": BUCKET, "Key": obj.key}
    )


def test_every_s3_write_is_conditional_on_its_key_being_free(
    history: Engine, s3: tuple[Target, Stubber]
) -> None:
    target, stubber = s3
    _expect_listings(stubber, [])
    for key in SETTLED_KEYS:
        stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": BUCKET,
                "Key": key,
                "Body": ANY,
                "Metadata": ANY,
                "ContentType": "application/gzip",
                "IfNoneMatch": "*",
            },
        )

    report = _upload(history, target)

    stubber.assert_no_pending_responses()
    assert report.written == HISTORY_OBJECTS - LATEST_VERSIONS


def test_objects_already_in_the_bucket_are_compared_and_not_sent_again(
    history: Engine, s3: tuple[Target, Stubber]
) -> None:
    target, stubber = s3
    stored = [item.obj for item in rebuilt(history) if not item.still_refetched]
    _expect_listings(stubber, stored)
    for obj in stored:
        _expect_head(stubber, obj)

    report = _upload(history, target)

    stubber.assert_no_pending_responses()
    assert (report.written, report.skipped) == (0, HISTORY_OBJECTS - LATEST_VERSIONS)


def test_a_refused_write_names_the_key_and_code_but_not_the_account(
    history: Engine, s3: tuple[Target, Stubber]
) -> None:
    target, stubber = s3
    _expect_listings(stubber, [])
    stubber.add_client_error(
        "put_object",
        service_error_code="AccessDenied",
        service_message="User: arn:aws:iam::123456789012:user/someone is not authorized",
        http_status_code=403,
        expected_params={
            name: ANY
            for name in ("Bucket", "Key", "Body", "Metadata", "ContentType", "IfNoneMatch")
        },
    )

    with pytest.raises(TargetError) as raised:
        _upload(history, target)

    assert str(raised.value) == f"cannot write {SETTLED_KEYS[0]}: AccessDenied"
