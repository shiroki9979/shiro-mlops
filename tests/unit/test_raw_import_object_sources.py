"""Where the import reads objects from: a local directory, S3 through the mirror, or the mirror alone."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import Settings
from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError, data_layer_s3_client
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.object_sources import (
    ListingFailedError,
    LocalDirectory,
    MirroredSource,
    MirrorWriteError,
    OfflineMirror,
    ReadFailedError,
)
from shiro_mlops.raw_import.s3 import S3Objects, object_source_from_settings
from shiro_mlops.raw_import.status import ImportErrorKind, ImportState, read_import_records
from shiro_mlops.raw_responses.destinations import METADATA_SUFFIX, LocalDirectoryDestination
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    LOCATIONS,
    OBSERVATIONS,
    SOURCES,
    SUPPLY_DEMAND,
    T0,
    FakeObjects,
    observations,
    one_object_of_every_source,
    supply_demand,
)

BUCKET = "raw-responses-test"
KEYED = {
    "RAW_RESPONSES_S3_BUCKET": BUCKET,
    "DATA_AWS_ACCESS_KEY_ID": "AKIADATALAYER",
    "DATA_AWS_SECRET_ACCESS_KEY": "data-layer-secret",
}


def _written(directory: Path, *objects: RawResponseObject) -> Path:
    for obj in objects:
        LocalDirectoryDestination(directory).put(obj)
    return directory


def test_a_directory_written_by_the_fetcher_is_an_original_that_can_be_verified(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    directory = _written(tmp_path / "raw", *one_object_of_every_source())
    before = {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    report = import_raw_responses(sqlite_engine, LocalDirectory(directory), locations=LOCATIONS)

    assert report.all_verified
    assert [source.newly_imported for source in report.sources] == [1] * 6
    assert {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()} == before


def test_a_directory_lists_only_its_objects_in_key_order_after_the_start(tmp_path: Path) -> None:
    objects = [supply_demand(T0 + timedelta(hours=hours)) for hours in (30, 0, 10)]
    _written(tmp_path, *objects, observations(T0, {"466920": "20"}))
    unfinished = (tmp_path / objects[0].key).with_name(".partial-abc")
    unfinished.write_bytes(b"half")
    source = SOURCES[SUPPLY_DEMAND]
    keys = sorted(obj.key for obj in objects)

    assert [item.key for item in LocalDirectory(tmp_path).list_objects(source, None)] == keys
    assert [item.key for item in LocalDirectory(tmp_path).list_objects(source, keys[0])] == keys[1:]


def test_a_missing_directory_is_unreachable_and_a_missing_source_is_empty(tmp_path: Path) -> None:
    source = SOURCES[SUPPLY_DEMAND]
    with pytest.raises(ListingFailedError, match="not a directory"):
        list(LocalDirectory(tmp_path / "absent").list_objects(source, None))

    assert list(LocalDirectory(tmp_path).list_objects(source, None)) == []


def _mirrored(tmp_path: Path, *objects: RawResponseObject) -> tuple[FakeObjects, MirroredSource]:
    original = FakeObjects()
    original.add(*objects)
    return original, MirroredSource(original, LocalDirectory(tmp_path / "mirror"))


def test_a_download_is_kept_in_the_fetchers_layout_and_not_downloaded_again(tmp_path: Path) -> None:
    built = supply_demand(T0)
    original, mirrored = _mirrored(tmp_path, built)
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)

    first = mirrored.read(listed)
    path = tmp_path / "mirror" / built.key
    os.utime(path, (1, 1))
    second = mirrored.read(listed)

    assert first == second
    assert original.reads == [built.key]
    assert path.read_bytes() == built.body
    assert path.stat().st_mtime == 1
    mirror = LocalDirectoryDestination(tmp_path / "mirror")
    assert mirror.read_metadata(built.key) == built.metadata
    assert sorted(item.name for item in path.parent.iterdir()) == [
        path.name,
        f"{path.name}{METADATA_SUFFIX}",
    ]


@pytest.mark.parametrize("damage", ["body", "whole_other_object", "sidecar", "no_sidecar"])
def test_a_mirror_copy_that_fails_either_check_is_replaced_from_the_original(
    damage: str, tmp_path: Path
) -> None:
    """``whole_other_object`` agrees with its own metadata, so only the listing's ETag tells."""
    built = supply_demand(T0)
    original, mirrored = _mirrored(tmp_path, built)
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)
    path = tmp_path / "mirror" / built.key
    sidecar = Path(f"{path}{METADATA_SUFFIX}")
    _written(
        tmp_path / "mirror", supply_demand(T0, 1.0) if damage == "whole_other_object" else built
    )
    if damage == "body":
        path.write_bytes(b"truncated")
    elif damage == "sidecar":
        sidecar.write_text("{", encoding="utf-8")
    elif damage == "no_sidecar":
        sidecar.unlink()

    assert mirrored.read(listed).body == built.body

    assert original.reads == [built.key]
    assert path.read_bytes() == built.body
    assert json.loads(sidecar.read_text(encoding="utf-8")) == built.metadata.to_mapping()


def test_a_mirror_that_cannot_be_written_says_where_and_whose_it_should_be(tmp_path: Path) -> None:
    built = supply_demand(T0)
    _, mirrored = _mirrored(tmp_path, built)
    (tmp_path / "mirror").write_text("a file where the directory should be", encoding="utf-8")
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)

    with pytest.raises(MirrorWriteError, match=str(tmp_path / "mirror")) as refused:
        mirrored.read(listed)
    assert str(refused.value).endswith(f"give them to the owner of {tmp_path}")


def test_a_rebuild_reads_the_mirror_first_and_works_offline_from_it(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    objects = one_object_of_every_source()
    original, mirrored = _mirrored(tmp_path, *objects)
    import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS)
    original.reads.clear()
    (tmp_path / "mirror" / objects[0].key).write_bytes(b"damaged")
    (tmp_path / "mirror" / objects[1].key).unlink()

    online = import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS, rebuild=True)

    assert online.all_verified
    assert sorted(original.reads) == sorted(obj.key for obj in objects[:2])

    (tmp_path / "mirror" / objects[0].key).write_bytes(b"damaged again")
    offline = import_raw_responses(
        sqlite_engine, OfflineMirror(tmp_path / "mirror"), locations=LOCATIONS, rebuild=True
    )

    assert [source.newly_imported for source in offline.sources] == [0, 1, 1, 1, 1, 1]
    assert [source.unparseable for source in offline.sources] == [0] * 6
    records = read_import_records(sqlite_engine)
    assert {record.status.state for record in records.values()} == {ImportState.UNREACHABLE}
    assert "1 damaged copies" in records[SUPPLY_DEMAND].status.last_error.message


def test_a_damaged_copy_an_offline_import_left_out_keeps_the_source_unverified(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    """A later object moves the watermark past it, out of the next incremental listing's reach."""
    day = timedelta(days=1)
    damaged, later = supply_demand(T0 + day), supply_demand(T0 + 3 * day)
    original, mirrored = _mirrored(tmp_path, supply_demand(T0))
    assert import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS).all_verified
    original.add(damaged, later)
    _written(tmp_path / "mirror", damaged, later)
    (tmp_path / "mirror" / damaged.key).write_bytes(b"damaged")
    import_raw_responses(sqlite_engine, OfflineMirror(tmp_path / "mirror"), locations=LOCATIONS)

    import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS)

    status = read_import_records(sqlite_engine)[SUPPLY_DEMAND].status
    assert status.state is ImportState.INCONSISTENT
    assert status.last_error.kind is ImportErrorKind.FULL_COMPARISON_NOT_PASSED
    full = import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS, full_comparison=True)
    assert full.all_verified and full.sources[0].newly_imported == 1


def test_an_object_the_mirror_lacked_offline_keeps_the_source_unverified_until_it_is_imported(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    """The offline import cannot tell it is missing, and moved the watermark past it."""
    day = timedelta(days=1)
    missing, later = supply_demand(T0 + day), supply_demand(T0 + 3 * day)
    original, mirrored = _mirrored(tmp_path, supply_demand(T0))
    assert import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS).all_verified
    original.add(missing, later)
    _written(tmp_path / "mirror", later)
    import_raw_responses(sqlite_engine, OfflineMirror(tmp_path / "mirror"), locations=LOCATIONS)

    import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS)

    status = read_import_records(sqlite_engine)[SUPPLY_DEMAND].status
    assert status.state is ImportState.INCONSISTENT
    assert status.last_error.kind is ImportErrorKind.FULL_COMPARISON_NOT_PASSED
    full = import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS, full_comparison=True)
    assert full.all_verified and full.sources[0].newly_imported == 1


def test_an_offline_import_that_records_nothing_leaves_the_last_full_comparison_passed(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    _, mirrored = _mirrored(tmp_path, *one_object_of_every_source())
    import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS)
    import_raw_responses(sqlite_engine, OfflineMirror(tmp_path / "mirror"), locations=LOCATIONS)

    assert import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS).all_verified


def _as_root(
    monkeypatch: pytest.MonkeyPatch, owned: dict[Path, tuple[int, int]], *, refuse: bool = False
) -> None:
    """Look like root wherever the tests run: all is root's but ``owned`` and what is given away."""
    owners = {path.stat().st_ino: owner for path, owner in owned.items()}
    stat = Path.stat

    def stat_with_owner(path: Path, **options: bool) -> os.stat_result:
        found = stat(path, **options)
        return os.stat_result((*found[:4], *owners.get(found.st_ino, (0, 0)), *found[6:]))

    def chown(path: Path, uid: int, gid: int) -> None:
        if refuse:
            raise PermissionError(1, "Operation not permitted", str(path))
        owners[stat(path).st_ino] = (uid, gid)

    monkeypatch.setattr(Path, "stat", stat_with_owner)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", chown)


def _owners(mirror: Path) -> list[tuple[int, int]]:
    return [(path.stat().st_uid, path.stat().st_gid) for path in [mirror, *mirror.rglob("*")]]


def test_what_root_adds_to_the_mirror_goes_to_the_owner_of_the_folder_it_is_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = supply_demand(T0)
    _, mirrored = _mirrored(tmp_path, built)
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)
    _as_root(monkeypatch, {tmp_path: (12345, 54321)})

    mirrored.read(listed)

    assert _owners(tmp_path / "mirror") == [(12345, 54321)] * 5


def test_a_mirror_whose_owner_cannot_be_set_is_kept_with_one_warning(
    tmp_path: Path,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    objects = one_object_of_every_source()
    _, mirrored = _mirrored(tmp_path, *objects)
    _as_root(monkeypatch, {tmp_path: (12345, 54321)}, refuse=True)

    report = import_raw_responses(sqlite_engine, mirrored, locations=LOCATIONS)

    assert report.all_verified
    assert all((tmp_path / "mirror" / built.key).is_file() for built in objects)
    [warning] = [record for record in caplog.records if record.levelname == "WARNING"]
    assert str(tmp_path / "mirror") in warning.getMessage()
    assert "Operation not permitted" in warning.getMessage()


def test_an_import_not_run_by_root_sets_no_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = supply_demand(T0)
    _, mirrored = _mirrored(tmp_path, built)
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)
    _as_root(monkeypatch, {tmp_path: (12345, 54321)})
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    mirrored.read(listed)

    assert (tmp_path / "mirror" / built.key).is_file()
    assert _owners(tmp_path / "mirror") == [(0, 0)] * 5


@contextmanager
def _acting_as(user: int) -> Iterator[None]:
    """Give this process, which runs as root, the rights of ``user`` alone."""
    groups = os.getgroups()
    os.setgroups([])
    os.setegid(user)
    os.seteuid(user)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(groups)


@pytest.mark.skipif(os.geteuid() != 0, reason="only root can act as two users")
def test_the_hosts_user_adds_to_and_repairs_the_mirror_root_writes() -> None:
    host_user = 12345
    first, same_day, next_day, last = (
        supply_demand(T0 + after)
        for after in (timedelta(), timedelta(minutes=10), timedelta(days=1), timedelta(days=1.1))
    )
    # WHY-NOT(TemporaryDirectory): only root can enter the folders above pytest's tmp_path.
    with TemporaryDirectory() as made:
        data = Path(made)
        os.chown(data, host_user, host_user)
        original, mirrored = _mirrored(data, first, same_day, next_day, last)
        listed = {item.key: item for item in mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)}
        mirrored.read(listed[first.key])
        (data / "mirror" / first.key).write_bytes(b"damaged")

        with _acting_as(host_user):
            for built in (same_day, next_day, first):
                mirrored.read(listed[built.key])
        mirrored.read(listed[last.key])

        for built in (first, same_day, next_day, last):
            assert (data / "mirror" / built.key).read_bytes() == built.body
        assert set(_owners(data / "mirror")) == {(host_user, host_user)}


def _unreadable(monkeypatch: pytest.MonkeyPatch, sidecar: Path) -> None:
    """Deny reading the file, which its mode cannot do to root."""
    read_text = Path.read_text

    def denied(path: Path, *args: object, **options: object) -> str:
        if path == sidecar:
            raise PermissionError(13, "Permission denied", str(path))
        return read_text(path, *args, **options)

    monkeypatch.setattr(Path, "read_text", denied)


def test_a_sidecar_that_cannot_be_read_is_a_failed_read_not_damaged_content(
    tmp_path: Path, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = supply_demand(T0)
    directory = LocalDirectory(_written(tmp_path / "raw", built))
    with monkeypatch.context() as patch:
        _unreadable(patch, tmp_path / "raw" / f"{built.key}{METADATA_SUFFIX}")
        import_raw_responses(sqlite_engine, directory, locations=LOCATIONS)

    status = read_import_records(sqlite_engine)[SUPPLY_DEMAND].status
    assert status.state is ImportState.UNREACHABLE
    assert status.last_error.kind is ImportErrorKind.READ_FAILED
    assert status.unparseable_count == 0
    again = import_raw_responses(
        sqlite_engine, directory, locations=LOCATIONS, full_comparison=True
    )
    assert again.all_verified and again.sources[0].newly_imported == 1


def test_a_mirror_copy_whose_sidecar_cannot_be_read_is_downloaded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = supply_demand(T0)
    original, mirrored = _mirrored(tmp_path, built)
    [listed] = mirrored.list_objects(SOURCES[SUPPLY_DEMAND], None)
    _written(tmp_path / "mirror", built)
    _unreadable(monkeypatch, tmp_path / "mirror" / f"{built.key}{METADATA_SUFFIX}")

    assert mirrored.read(listed).body == built.body

    assert original.reads == [built.key]


def _client():
    return data_layer_s3_client(Settings(_env_file=None, **KEYED))


def _listing(objects: list[RawResponseObject], *, token: str | None = None) -> dict:
    page = {
        "IsTruncated": token is not None,
        "Contents": [
            {"Key": item.key, "ETag": f'"{item.etag}"', "Size": item.size}
            for item in _listed(objects)
        ],
    }
    return page | ({"NextContinuationToken": token} if token else {})


def _listed(objects: list[RawResponseObject]):
    source = FakeObjects()
    source.add(*objects)
    return [item for declared in SOURCES.values() for item in source.list_objects(declared, None)]


def _download(obj: RawResponseObject) -> dict:
    return {
        "Body": StreamingBody(BytesIO(obj.body), len(obj.body)),
        "Metadata": obj.metadata.to_mapping(),
    }


def test_s3_import_rebuild_and_reparse_only_list_and_read(
    tmp_path: Path, sqlite_engine: Engine
) -> None:
    """The stubber raises on any request not listed here, so a write or delete would fail."""
    client = _client()
    objects = one_object_of_every_source()
    by_source = {obj.metadata.source: obj for obj in objects}
    source = MirroredSource(S3Objects(client, BUCKET), LocalDirectory(tmp_path / "mirror"))
    prefixes = {source_id: f"source={source_id}/" for source_id in SOURCES}
    with Stubber(client) as stubber:
        for source_id, prefix in prefixes.items():
            obj = by_source[source_id]
            stubber.add_response(
                "list_objects_v2", _listing([obj]), {"Bucket": BUCKET, "Prefix": prefix}
            )
            stubber.add_response("get_object", _download(obj), {"Bucket": BUCKET, "Key": obj.key})
        assert import_raw_responses(sqlite_engine, source, locations=LOCATIONS).all_verified

        for source_id, prefix in [*prefixes.items(), *prefixes.items()]:
            stubber.add_response(
                "list_objects_v2",
                _listing([by_source[source_id]]),
                {"Bucket": BUCKET, "Prefix": prefix},
            )
        assert import_raw_responses(
            sqlite_engine, source, locations=LOCATIONS, rebuild=True
        ).all_verified

        for source_id, prefix in prefixes.items():
            stubber.add_response(
                "list_objects_v2",
                _listing([by_source[source_id]]),
                {"Bucket": BUCKET, "Prefix": prefix},
            )
        assert import_raw_responses(
            sqlite_engine, source, locations=LOCATIONS, reparse=True, full_comparison=True
        ).all_verified
        stubber.assert_no_pending_responses()


def test_s3_lists_every_page_after_the_start() -> None:
    client = _client()
    first, second = supply_demand(T0), supply_demand(T0 + timedelta(minutes=10))
    asked = {"Bucket": BUCKET, "Prefix": f"source={SUPPLY_DEMAND}/", "StartAfter": "source=a"}
    with Stubber(client) as stubber:
        stubber.add_response("list_objects_v2", _listing([first], token="next"), asked)
        stubber.add_response(
            "list_objects_v2", _listing([second]), {**asked, "ContinuationToken": "next"}
        )

        listed = list(S3Objects(client, BUCKET).list_objects(SOURCES[SUPPLY_DEMAND], "source=a"))

    assert listed == _listed([first, second])


def test_s3_failures_are_unreachable_and_name_no_account() -> None:
    client = _client()
    told = "User: arn:aws:iam::123456789012:user/shiro is not authorized"
    [listed] = _listed([observations(T0, {"466920": "20"})])
    with Stubber(client) as stubber:
        stubber.add_client_error("list_objects_v2", "AccessDenied", told, 403)
        with pytest.raises(ListingFailedError) as listing:
            list(S3Objects(client, BUCKET).list_objects(SOURCES[OBSERVATIONS], None))
        stubber.add_client_error("get_object", "NoSuchKey", told, 404)
        with pytest.raises(ReadFailedError) as reading:
            S3Objects(client, BUCKET).read(listed)

    assert str(listing.value) == "ListObjectsV2 failed: AccessDenied"
    assert str(reading.value) == f"GetObject {listed.key} failed: NoSuchKey"


@pytest.mark.parametrize("missing", ["DATA_AWS_ACCESS_KEY_ID", "DATA_AWS_SECRET_ACCESS_KEY"])
def test_a_bucket_without_the_data_layer_key_fails_and_names_the_variable(
    missing: str, monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    """The upload user's key is in the environment, where boto3's default chain would find it."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAUPLOADUSER")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "upload-secret")
    create_client = mocker.patch("boto3.client", wraps=boto3.client)
    settings = Settings(_env_file=None, **{**KEYED, missing: ""})

    with pytest.raises(MissingDataLayerKeyError) as error:
        object_source_from_settings(settings)

    [present] = {"DATA_AWS_ACCESS_KEY_ID", "DATA_AWS_SECRET_ACCESS_KEY"} - {missing}
    assert missing in str(error.value) and present not in str(error.value)
    assert "secret" not in str(error.value)
    create_client.assert_not_called()


def test_s3_requests_are_signed_with_the_data_layer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAUPLOADUSER")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "upload-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "upload-token")

    client = data_layer_s3_client(Settings(_env_file=None, AWS_DEFAULT_REGION="us-west-2", **KEYED))
    url = client.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": "k"})

    assert "AKIADATALAYER" in url
    assert "AKIAUPLOADUSER" not in url and "upload-token" not in url
    assert client.meta.region_name == "us-west-2"


def test_the_source_follows_the_bucket_setting_and_offline_needs_no_key(tmp_path: Path) -> None:
    without_bucket = Settings(_env_file=None, DATA_DIR=tmp_path)
    keyless = Settings(_env_file=None, DATA_DIR=tmp_path, RAW_RESPONSES_S3_BUCKET=BUCKET)

    local = object_source_from_settings(without_bucket)
    offline = object_source_from_settings(keyless, offline=True)

    assert type(local) is LocalDirectory and local.directory == tmp_path / "raw-responses"
    assert not local.offline
    assert type(offline) is OfflineMirror and offline.offline
    assert offline.directory == tmp_path / "raw-responses"
    assert isinstance(
        object_source_from_settings(Settings(_env_file=None, **KEYED), directory=tmp_path),
        MirroredSource,
    )


def test_importing_is_enabled_by_the_bucket_alone() -> None:
    assert not Settings(_env_file=None).raw_import_enabled
    assert not Settings(_env_file=None, DATA_AWS_ACCESS_KEY_ID="AKIADATALAYER").raw_import_enabled
    assert Settings(_env_file=None, RAW_RESPONSES_S3_BUCKET=BUCKET).raw_import_enabled
