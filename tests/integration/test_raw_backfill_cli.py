"""The backfill command, run against a SQLite database and a local directory or an offline S3."""

import gzip
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from pydantic import SecretStr
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_backfill import cli
from shiro_mlops.raw_backfill.audit import CHECKS
from shiro_mlops.raw_backfill.rebuild import AuditItem
from shiro_mlops.raw_import import cli as import_cli
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from tests.backfill_rows import BROKEN_ROWS, execute, ingest, ingest_history
from tests.raw_import_objects import SUPPLY_DEMAND, T0, supply_demand


@pytest.fixture
def history(sqlite_engine: Engine) -> Engine:
    ingest_history(sqlite_engine)
    return sqlite_engine


def _command(action: str, engine: Engine, *options: str) -> list[str]:
    return [action, "--database", str(engine.url), *options]


def _files(engine: Engine, tmp_path: Path) -> dict[str, bytes]:
    """Every byte of the database's directory and of the test's own."""
    folders = (Path(str(engine.url.database)).parent, tmp_path)
    return {
        str(path): path.read_bytes()
        for folder in folders
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_a_passing_audit_prints_every_item_and_exits_zero(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _files(history, tmp_path)

    assert cli.main(_command("audit", history)) == 0

    printed = capsys.readouterr().out
    assert f"{SUPPLY_DEMAND}: 2 objects\n  key_collision: 0\n" in printed
    for item in ("unit_slot_without_header", "observation_without_batch"):
        assert f"  {item}: 0" in printed
    assert _files(history, tmp_path) == before


def test_an_audit_that_finds_problems_names_their_rows_and_exits_non_zero(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = BROKEN_ROWS["a township row without release"]
    execute(history, broken.statement)
    before = _files(history, tmp_path)

    assert cli.main(_command("audit", history)) == 1

    printed = capsys.readouterr().out
    assert f"  forecast_row_without_release: 2\n    {broken.row}\n" in printed
    assert _files(history, tmp_path) == before


def test_a_problem_its_source_is_not_listed_as_checked_for_is_printed_all_the_same(
    history: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = BROKEN_ROWS["a township row without release"]
    monkeypatch.setitem(CHECKS, broken.source_id, (AuditItem.KEY_COLLISION,))
    execute(history, broken.statement)

    assert cli.main(_command("audit", history)) == 1

    assert f"  {broken.item}: 2\n    {broken.row}\n" in capsys.readouterr().out


def test_only_the_first_rows_of_an_item_are_named_unless_all_are_asked_for(
    sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    ingest(sqlite_engine, *(supply_demand(T0 + timedelta(minutes=10 * at)) for at in range(12)))
    execute(sqlite_engine, "UPDATE raw_taipower_supply_demand_snapshot SET raw_payload = NULL")

    cli.main(_command("audit", sqlite_engine))
    printed = capsys.readouterr().out
    assert "  unusable_payload: 12\n" in printed
    assert printed.count("observed_at=") == 10
    assert "    and 2 more; --all-rows names them" in printed

    cli.main(_command("audit", sqlite_engine, "--all-rows"))
    printed = capsys.readouterr().out
    assert printed.count("observed_at=") == 12
    assert "more" not in printed


def test_a_preview_prints_counts_and_sizes_and_writes_nothing(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _files(history, tmp_path)
    contents = [
        b'{"records":[{"curr_load":"3000.0","curr_util_rate":"80.5"}]}',
        b'{"records":[{"curr_load":"3100.5","curr_util_rate":"80.5"}]}',
    ]
    size = sum(len(gzip.compress(content, mtime=0)) for content in contents)

    assert cli.main(_command("preview", history)) == 0

    printed = capsys.readouterr().out
    assert f"{SUPPLY_DEMAND}: 2 objects, {size} bytes" in printed
    assert "cwa_forecast_f_d0047_091: 0 objects, 0 bytes; 1 left out" in printed
    assert _files(history, tmp_path) == before

    cli.main(_command("preview", history, "--include-refetched-forecasts"))
    assert "cwa_forecast_f_d0047_091: 1 objects" in capsys.readouterr().out


def test_an_uploaded_directory_can_be_imported_and_uploaded_to_again(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "raw"
    command = _command(
        "upload", history, "--output-dir", str(directory), "--include-refetched-forecasts"
    )

    assert cli.main(command) == 0
    assert "written 11, skipped 0, left out 0" in capsys.readouterr().out
    assert cli.main(command) == 0
    assert "written 0, skipped 11, left out 0" in capsys.readouterr().out

    imported = f"sqlite:///{tmp_path / 'imported.db'}"
    assert import_cli.main(["--database", imported, "--mirror-dir", str(directory)]) == 0


def test_an_upload_that_meets_other_content_lists_the_keys(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    taken = supply_demand(T0, 9999.0)
    LocalDirectoryDestination(tmp_path / "raw").put(taken)

    assert cli.main(_command("upload", history, "--output-dir", str(tmp_path / "raw"))) == 1

    assert taken.key in capsys.readouterr().err
    written = [path for path in (tmp_path / "raw").rglob("*.gz")]
    assert written == [tmp_path / "raw" / taken.key]


def test_an_upload_stopped_by_leftover_metadata_says_which_file_to_remove(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "raw"
    command = _command("upload", history, "--output-dir", str(directory))
    assert cli.main(command) == 0
    [interrupted, *_] = sorted(directory.rglob("*.json.gz"))
    interrupted.unlink()
    capsys.readouterr()

    assert cli.main(command) == 1

    leftover = Path(f"{interrupted}.metadata.json")
    assert capsys.readouterr().err.endswith(
        f"remove {leftover} before running again. "
        "Objects already written stay; run again to go on.\n"
    )
    leftover.unlink()
    assert cli.main(command) == 0


def test_an_upload_of_broken_rows_names_them_and_writes_nothing(
    history: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = BROKEN_ROWS["an empty payload"]
    execute(history, broken.statement)

    assert cli.main(_command("upload", history, "--output-dir", str(tmp_path / "raw"))) == 1

    output = capsys.readouterr()
    assert f"{broken.row}: raw_payload is empty" in output.out
    assert "nothing was written" in output.err
    assert not (tmp_path / "raw").exists()


@pytest.mark.parametrize(
    "destination",
    [[], ["--bucket", ""], ["--output-dir", ""], ["--bucket", "b", "--output-dir", "d"]],
    ids=["none", "empty bucket", "empty directory", "both"],
)
def test_an_upload_needs_one_named_destination(
    destination: list[str],
    history: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Not even the bucket the import is configured with stands in for it."""
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "configured-bucket")
    monkeypatch.chdir(tmp_path)
    before = _files(history, tmp_path)

    with pytest.raises(SystemExit) as raised:
        cli.main(_command("upload", history, *destination))

    assert raised.value.code == 2
    printed = capsys.readouterr().err
    assert "--bucket" in printed and "--output-dir" in printed
    assert _files(history, tmp_path) == before


class _Body:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def stream(self, **_: Any) -> list[bytes]:
        return [self._content]


@dataclass
class _EmptyBucket:
    """Answers every S3 request in place of the network and keeps what it was signed with."""

    requests: list[AWSPreparedRequest] = field(default_factory=list)

    def answer(self, request: AWSPreparedRequest, **_: Any) -> AWSResponse:
        self.requests.append(request)
        listing = b"<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>"
        body = listing if request.method == "GET" else b""
        return AWSResponse(request.url, 200, {}, _Body(body))

    def signed_with(self) -> set[str]:
        headers = [request.headers["Authorization"] for request in self.requests]
        texts = [value.decode() if isinstance(value, bytes) else value for value in headers]
        return {text.split("Credential=")[1].split("/")[0] for text in texts}


def test_s3_is_signed_with_the_operators_credentials_and_never_a_key_of_settings(
    history: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = {
        "AWS_ACCESS_KEY_ID": "AKIAFORECASTVIEW",
        "AWS_SECRET_ACCESS_KEY": "forecast-view-secret",
        "DATA_AWS_ACCESS_KEY_ID": "AKIADATALAYER",
        "DATA_AWS_SECRET_ACCESS_KEY": "data-layer-secret",
    }
    (tmp_path / ".env").write_text("".join(f"{name}={value}\n" for name, value in keys.items()))
    monkeypatch.chdir(tmp_path)
    for name, value in keys.items():
        secret = isinstance(getattr(settings, name), SecretStr)
        monkeypatch.setattr(settings, name, SecretStr(value) if secret else value)
    for name in ("DATA_AWS_ACCESS_KEY_ID", "DATA_AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, keys[name])
    (tmp_path / "credentials").write_text(
        "[default]\naws_access_key_id = AKIAOPERATOR\naws_secret_access_key = operator-secret\n"
    )
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    bucket = _EmptyBucket()
    build = boto3.client

    def offline_client(*args: Any, **options: Any) -> Any:
        client = build(*args, **options)
        client.meta.events.register("before-send.s3", bucket.answer)
        return client

    monkeypatch.setattr(boto3, "client", offline_client)
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)

    assert cli.main(_command("upload", history, "--bucket", "raw-responses-test")) == 0

    assert bucket.signed_with() == {"AKIAOPERATOR"}
    written = [request for request in bucket.requests if request.method == "PUT"]
    assert len(written) == 9
    assert {request.headers["If-None-Match"] for request in written} == {b"*"}


def test_a_database_that_cannot_be_read_is_reported_without_its_password(
    capsys: pytest.CaptureFixture[str],
) -> None:
    uri = "postgresql+psycopg2://operator:s3cr3t@127.0.0.1:1/nowhere"

    assert cli.main(["audit", "--database", uri]) == 1

    output = capsys.readouterr()
    assert "OperationalError" in output.err
    assert "s3cr3t" not in output.out + output.err


@pytest.mark.parametrize(
    "uri", ["", "not a uri", "postgresql://u:p@s3cr:et@host/db", "postgresql://u:p@s3cret@host/db"]
)
def test_a_malformed_database_uri_is_refused_without_quoting_it(
    uri: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["audit", "--database", uri])

    assert raised.value.code == 2
    assert "s3cr" not in capsys.readouterr().err


@pytest.mark.parametrize("action", ["audit", "preview", "upload"])
def test_a_missing_sqlite_file_is_refused_and_not_created(
    action: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = ["--output-dir", str(tmp_path / "raw")] if action == "upload" else []

    with pytest.raises(SystemExit) as raised:
        cli.main([action, "--database", f"sqlite:///{tmp_path / 'missing.db'}", *destination])

    assert raised.value.code == 2
    assert "--database names no existing SQLite file" in capsys.readouterr().err
    assert not (tmp_path / "missing.db").exists()
    assert not (tmp_path / "raw").exists()
