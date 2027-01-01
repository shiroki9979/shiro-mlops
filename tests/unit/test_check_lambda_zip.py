"""Offline tests for scripts/check_lambda_zip.py, the check of a Lambda zip's actual entries.

`make infra-check` runs it on both zips the data layer's `terraform test` built
(docs/reference/cloud-fetch.md §3). Each test builds a small `src/` tree and a zip in tmp_path.
"""

from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest
from check_lambda_zip import main

FETCHER_FILES = {
    "shiro_mlops/__init__.py": b'__version__ = "0.4.0"\n',
    "shiro_mlops/raw_responses/__init__.py": b'"""Raw responses."""\n',
    "shiro_mlops/raw_responses/lambda_handler.py": b"def handler(event, context): ...\n",
    "shiro_mlops/raw_responses/sources.json": b'{"sources": []}\n',
}
OTHER_FILES = {
    "shiro_mlops/raw_responses/__pycache__/lambda_handler.cpython-313.pyc": b"\x00bytecode",
    "shiro_mlops/core/config.py": b"settings = None\n",
    "shiro_mlops/raw_responses/README.md": b"notes\n",
}


@pytest.fixture
def src(tmp_path: Path) -> Path:
    root = tmp_path / "src"
    for name, content in {**FETCHER_FILES, **OTHER_FILES}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def _zip(path: Path, entries: dict[str, tuple[bytes, int]], *, ms_dos: str | None = None) -> Path:
    """Unix entries of the given modes; the ``ms_dos`` entry as MS-DOS, archive bit only."""
    with zipfile.ZipFile(path, "w") as archive:
        for name, (content, mode) in entries.items():
            info = zipfile.ZipInfo(name, date_time=(2049, 1, 1, 0, 0, 0))
            info.create_system, info.external_attr = (
                (0, 0x20) if name == ms_dos else (3, mode << 16)
            )
            archive.writestr(info, content)
    return path


def _fetcher_entries() -> dict[str, tuple[bytes, int]]:
    return {name: (content, stat.S_IFREG | 0o644) for name, content in FETCHER_FILES.items()}


def _check(zip_path: Path, src: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    exit_code = main([str(zip_path), "--package", "raw_responses", "--src", str(src)])
    return exit_code, capsys.readouterr().err


def test_a_zip_of_exactly_the_fetcher_files_passes(tmp_path: Path, src: Path, capsys) -> None:
    exit_code, errors = _check(_zip(tmp_path / "fetch.zip", _fetcher_entries()), src, capsys)

    assert exit_code == 0
    assert errors == ""


@pytest.mark.parametrize(
    "extra",
    [
        "shiro_mlops/raw_responses/__pycache__/lambda_handler.cpython-313.pyc",
        "shiro_mlops/core/config.py",
        "shiro_mlops/raw_responses/README.md",
        "tests/unit/test_raw_responses_fetch.py",
        "shiro_mlops/",
    ],
    ids=["bytecode", "other-subpackage", "other-file", "tests", "directory-entry"],
)
def test_any_other_entry_fails_and_is_named(tmp_path: Path, src: Path, extra: str, capsys) -> None:
    entries = _fetcher_entries()
    entries[extra] = (b"", stat.S_IFREG | 0o644)

    exit_code, errors = _check(_zip(tmp_path / "fetch.zip", entries), src, capsys)

    assert exit_code == 1
    assert f"unexpected entry {extra}" in errors


def test_a_missing_fetcher_file_fails_and_is_named(tmp_path: Path, src: Path, capsys) -> None:
    entries = _fetcher_entries()
    del entries["shiro_mlops/raw_responses/sources.json"]

    exit_code, errors = _check(_zip(tmp_path / "fetch.zip", entries), src, capsys)

    assert exit_code == 1
    assert "missing entry shiro_mlops/raw_responses/sources.json" in errors


@pytest.mark.parametrize("mode", [0o600, 0o755, 0o666], ids=oct)
def test_an_entry_whose_mode_is_not_0644_fails(
    tmp_path: Path, src: Path, mode: int, capsys
) -> None:
    entries = _fetcher_entries()
    entries["shiro_mlops/raw_responses/lambda_handler.py"] = (
        FETCHER_FILES["shiro_mlops/raw_responses/lambda_handler.py"],
        stat.S_IFREG | mode,
    )

    exit_code, errors = _check(_zip(tmp_path / "fetch.zip", entries), src, capsys)

    assert exit_code == 1
    assert f"lambda_handler.py has mode {stat.S_IFREG | mode:o}, expected 100644" in errors


def test_an_entry_without_a_unix_mode_fails(tmp_path: Path, src: Path, capsys) -> None:
    """MS-DOS entries carry no permissions, and Lambda may then be unable to read the file."""
    zip_path = _zip(tmp_path / "fetch.zip", _fetcher_entries(), ms_dos="shiro_mlops/__init__.py")

    exit_code, errors = _check(zip_path, src, capsys)

    assert exit_code == 1
    assert "shiro_mlops/__init__.py has mode 0" in errors


def test_an_entry_that_differs_from_its_source_file_fails(
    tmp_path: Path, src: Path, capsys
) -> None:
    entries = _fetcher_entries()
    entries["shiro_mlops/raw_responses/sources.json"] = (b"{}\n", stat.S_IFREG | 0o644)

    exit_code, errors = _check(_zip(tmp_path / "fetch.zip", entries), src, capsys)

    assert exit_code == 1
    assert "shiro_mlops/raw_responses/sources.json differs from src/" in errors


def test_each_package_is_checked_against_its_own_files(tmp_path: Path, src: Path, capsys) -> None:
    """The forwarder's zip holding the fetcher's files fails, and its own files pass."""
    discord = {
        "shiro_mlops/__init__.py": FETCHER_FILES["shiro_mlops/__init__.py"],
        "shiro_mlops/discord/webhook.py": b"def send_message(): ...\n",
    }
    (src / "shiro_mlops/discord").mkdir()
    (src / "shiro_mlops/discord/webhook.py").write_bytes(discord["shiro_mlops/discord/webhook.py"])
    arguments = ["--package", "discord", "--src", str(src)]
    entries = {name: (content, stat.S_IFREG | 0o644) for name, content in discord.items()}

    own = _zip(tmp_path / "notify.zip", entries)
    fetcher = _zip(tmp_path / "fetch.zip", _fetcher_entries())

    assert main([str(own), *arguments]) == 0
    assert main([str(fetcher), *arguments]) == 1
    assert "missing entry shiro_mlops/discord/webhook.py" in capsys.readouterr().err


def test_a_missing_zip_exits_2(tmp_path: Path, src: Path, capsys) -> None:
    exit_code, errors = _check(tmp_path / "absent.zip", src, capsys)

    assert exit_code == 2
    assert "cannot read" in errors
