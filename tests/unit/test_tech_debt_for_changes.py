"""Offline tests for scripts/tech_debt_for_changes.py, against a throwaway git repository.

The GitHub API is a fake that serves numbered pages, or a `gh` executable that fails.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tech_debt_for_changes import main, named_files

MONITORING = "src/shiro_mlops/ml_tasks/monitoring.py"
TRIGGER = "## Trigger\n\nNext change to the report.\n\n## Source\n\nA review.\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose branch `topic` changes one file and renames another."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")
    monkeypatch.chdir(tmp_path)
    _git("init", "-q", "-b", "dev")
    _write("docs/old-name.md", "A guide that only moves.\n")
    _commit()
    _git("checkout", "-q", "-b", "topic")
    _write(MONITORING, "REPORT = 1\n")
    _git("mv", "docs/old-name.md", "docs/new-name.md")
    _commit()
    _git("checkout", "-q", "dev")
    _write("docs/only-on-dev.md", "Landed after the branch point.\n")
    _commit()
    return tmp_path


def _git(*args: str) -> None:
    identity = ("-c", "user.name=A", "-c", "user.email=a@example.com", "-c", "commit.gpgsign=false")
    subprocess.run(["git", *identity, *args], check=True, capture_output=True)


def _write(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")


def _commit() -> None:
    _git("add", "-A")
    _git("commit", "-q", "-m", "change")


def _issue(number: int, body: str | None, **extra: Any) -> dict[str, Any]:
    return {"number": number, "title": f"Debt {number}", "body": body, **extra}


def _serving(issues: list[dict[str, Any]]) -> Callable[..., Any]:
    def api(method: str, path: str) -> list[dict[str, Any]]:
        assert method == "GET"
        assert path.startswith("repos/acme/widgets/issues?")
        assert "labels=tech-debt" in path
        assert "state=open" in path
        page = re.search(r"[?&]page=(\d+)", path)
        assert page is not None
        start = (int(page.group(1)) - 1) * 100
        return issues[start : start + 100]

    return api


def _run(issues: list[dict[str, Any]]) -> int:
    return main(["--base", "dev", "--head", "topic"], api=_serving(issues))


@pytest.mark.parametrize(
    "text",
    [
        f"`{MONITORING}` has it.",
        f"See {MONITORING}:141.",
        "見ml_tasks/monitoring.py的報告",
        f"https://github.com/acme/widgets/blob/dev/{MONITORING}#L3",
    ],
    ids=["full-path", "line-number", "last-two-parts-in-chinese", "blob-url"],
)
def test_a_body_names_a_source_file_by_path_or_by_its_last_two_parts(text: str) -> None:
    assert named_files(text, [MONITORING]) == [MONITORING]


@pytest.mark.parametrize(
    ("text", "changed"),
    [
        ("`monitoring.py` alone", MONITORING),
        ("`subtasks/monitoring.py`", MONITORING),
        ("`tests/tasks/monitoring.py`", MONITORING),
        ("`tasks/monitoring.pyi`", MONITORING),
        ("`tasks/monitoring.py.bak`", MONITORING),
        ("`lab/pyproject.toml`", "pyproject.toml"),
        ("`tests/test_handoff.py`", "lab/tests/test_handoff.py"),
    ],
)
def test_part_of_another_name_or_path_does_not_match(text: str, changed: str) -> None:
    assert named_files(text, [changed]) == []


def test_a_matching_issue_is_listed_with_its_files_and_trigger(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = f"## Current state\n\n`{MONITORING}`\n\n{TRIGGER}".replace("\n", "\r\n")

    assert _run([_issue(7, body), _issue(8, "`src/other.py`\n\n" + TRIGGER)]) == 0

    out = capsys.readouterr().out
    assert "#7 Debt 7" in out
    assert MONITORING in out
    assert "Next change to the report." in out
    assert "A review." not in out
    assert "Debt 8" not in out
    assert out.splitlines()[-1].startswith("1 of 2 open tech-debt issues")


def test_both_names_of_a_renamed_file_count_as_changed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run([_issue(7, "`docs/old-name.md`"), _issue(8, "`docs/new-name.md`")])

    out = capsys.readouterr().out
    assert "#7" in out
    assert "#8" in out


def test_files_changed_only_on_the_base_do_not_count(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run([_issue(7, "`docs/only-on-dev.md`")]) == 0

    assert capsys.readouterr().out.startswith("0 of 1 open tech-debt issues")


def test_an_issue_without_a_trigger_section_says_so(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run([_issue(7, MONITORING)])

    assert "no ## Trigger section" in capsys.readouterr().out


def test_every_page_is_read_and_pull_requests_and_empty_bodies_are_left_out(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fillers = [_issue(number, None) for number in range(1, 101)]
    pull_request = _issue(200, MONITORING, pull_request={})

    _run([*fillers, pull_request, _issue(201, MONITORING)])

    out = capsys.readouterr().out
    assert "#201" in out
    assert "#200" not in out
    assert out.splitlines()[-1].startswith("1 of 101 open tech-debt issues")


def test_an_unknown_base_fails_with_what_git_said(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match=r"git diff .*no-such-ref") as failure:
        main(["--base", "no-such-ref"], api=_serving([]))

    assert failure.value.code not in (0, None)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("echo 'HTTP 403: refused' >&2; exit 1", "HTTP 403: refused"),
        ("echo '<html>not JSON</html>'", "cannot read the tech-debt issues"),
        (None, "cannot read the tech-debt issues"),
    ],
    ids=["refused", "not-json", "not-installed"],
)
def test_a_failed_lookup_is_an_error_and_never_an_empty_result(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str | None,
    message: str,
) -> None:
    tools = repo / "tools"
    tools.mkdir()
    git = subprocess.run(["which", "git"], check=True, capture_output=True, text=True)
    (tools / "git").symlink_to(git.stdout.strip())
    if script is not None:
        (tools / "gh").write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        (tools / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))

    with pytest.raises(SystemExit, match=message):
        main(["--base", "dev", "--head", "topic"])

    assert capsys.readouterr().out == ""
