"""Offline tests for scripts/tracker_links.py, which keeps links in GitHub issue text clickable.

Text written to GitHub from a Claude Code cloud session comes back with a long run of
non-whitespace text around a URL stored inside backticks, so the link no longer renders
(docs/agents/issue-tracker.md, Conventions). The GitHub API is replaced by a recording fake.
"""

from __future__ import annotations

from typing import Any

import pytest
from tracker_links import (
    FOOTER,
    deleted_branch_links,
    main,
    repo_slug,
    space_links,
    unsavable_urls,
    unwrap_links,
    wrapped_links,
)

ISSUE = "https://github.com/acme/widgets/issues"
LONG_SENTENCE = "與這裡的名稱相容，但其中「備份那張票多半會先建立這一層」已不成立：這一層由這裡建立，備份那張票沿用。"


def padded_to(byte_count: int) -> str:
    stem = f"{ISSUE}/1#"
    return stem + "a" * (byte_count - len(stem))


def test_a_url_stored_inside_padded_backticks_is_a_wrapped_link() -> None:
    text = f"稍早的那則[命名留言](`` {ISSUE}/590#issuecomment-1 ``)與這裡的名稱相容。"

    assert wrapped_links(text) == [f"{ISSUE}/590#issuecomment-1"]


def test_a_span_wrapping_whole_links_is_a_wrapped_link() -> None:
    text = f"營運驗收：`` [#621]({ISSUE}/621)、[#625]({ISSUE}/625)。 ``\n"

    assert wrapped_links(text) == [f"[#621]({ISSUE}/621)、[#625]({ISSUE}/625)。"]


@pytest.mark.parametrize(
    "text",
    [
        "容器以 `http://mlflow:5000` 列出既有 experiment。",
        "執行 `` curl https://example.com/health `` 確認。",
        f"```text\n[a](`` {ISSUE}/1 ``)\n```\n",
        f"[#621]({ISSUE}/621) 與 `site/` 目錄。",
    ],
    ids=["code-url", "padded-command", "fenced-block", "plain-link"],
)
def test_ordinary_code_and_links_are_not_wrapped_links(text: str) -> None:
    assert wrapped_links(text) == []


def test_unwrapping_restores_the_link_and_keeps_other_code_spans() -> None:
    text = f"見 [ADR-0015](`` {ISSUE}/15 ``)，產物放 `site/`。"

    assert unwrap_links(text) == f"見 [ADR-0015]({ISSUE}/15)，產物放 `site/`。"


def test_unwrapping_peels_spans_wrapped_again_by_later_writes() -> None:
    text = f"見 `` [PR：新增驗收](``` {ISSUE}/417 ```)（已合併）。 ``"

    assert unwrap_links(text) == f"見 [PR：新增驗收]({ISSUE}/417)（已合併）。"


def test_a_link_followed_by_a_long_unbroken_sentence_gets_a_space_after_it() -> None:
    text = f"稍早的那則[命名留言]({ISSUE}/590#issuecomment-1){LONG_SENTENCE}"

    assert space_links(text) == f"稍早的那則[命名留言]({ISSUE}/590#issuecomment-1) {LONG_SENTENCE}"


def test_the_space_goes_after_the_punctuation_that_follows_the_link() -> None:
    text = f"[#621]({ISSUE}/621)、[#625]({ISSUE}/625)、[#602]({ISSUE}/602)、[#624]({ISSUE}/624)。"

    spaced = space_links(text)

    assert spaced.replace(" ", "") == text
    assert spaced.startswith(f"[#621]({ISSUE}/621)、 [#625]")
    assert all(len(run.encode()) < 150 for run in spaced.split(" "))


@pytest.mark.parametrize(
    "text",
    [
        f"見 [#621]({ISSUE}/621)。",
        f"```text\n[命名留言]({ISSUE}/590){LONG_SENTENCE}\n```\n",
        f"`[命名留言]({ISSUE}/590){LONG_SENTENCE}`",
    ],
    ids=["short-run", "fenced-block", "code-span"],
)
def test_short_runs_and_code_are_left_as_written(text: str) -> None:
    assert space_links(text) == text


def test_a_url_of_150_bytes_cannot_be_saved_as_a_link() -> None:
    too_long = padded_to(150)
    text = f"[候選 3]({too_long}) 與 [候選 4]({padded_to(149)})"

    assert unsavable_urls(text) == [too_long]


def test_a_long_url_inside_code_is_not_reported() -> None:
    assert unsavable_urls(f"`{padded_to(200)}`") == []


BLOB = "https://github.com/acme/widgets/blob"
LIVE_REFS = frozenset({"dev", "main", "research/open-question", "v1.2.0"})


def test_a_link_into_a_branch_that_no_longer_exists_is_reported() -> None:
    gone = f"{BLOB}/research/aws-hosting-cost/docs/research/2026-11-18-aws-hosting-cost.md"
    text = f"研究檔：[aws-hosting-cost.md]({gone})（分支 `research/aws-hosting-cost`，不合併）"

    assert deleted_branch_links(text, "acme/widgets", LIVE_REFS) == [gone]


@pytest.mark.parametrize(
    "url",
    [
        f"{BLOB}/dev/docs/research/2026-11-18-aws-hosting-cost.md",
        f"{BLOB}/research/open-question/docs/research/draft.md",
        f"{BLOB}/v1.2.0/README.md",
        f"{BLOB}/ba55ae7287/docs/explanation/review.md#候選-3",
        f"{BLOB}/ba55ae7287d7405b999cbbf01c4739a35544b04e/README.md",
        "https://github.com/acme/widgets/tree/dev",
        "https://github.com/acme/widgets/issues/12",
        "https://github.com/other/project/blob/gone-branch/README.md",
    ],
    ids=["dev", "live-branch", "tag", "short-sha", "full-sha", "tree", "issue", "other-repo"],
)
def test_links_to_live_refs_commits_and_other_pages_are_not_reported(url: str) -> None:
    assert deleted_branch_links(f"見 [文件]({url})，以及後續。", "acme/widgets", LIVE_REFS) == []


def test_a_branch_named_inside_code_is_not_a_link() -> None:
    text = f"分支網址的寫法是 `{BLOB}/research/gone/README.md`。"

    assert deleted_branch_links(text, "acme/widgets", LIVE_REFS) == []


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/widgets.git",
        "git@github.com:acme/widgets.git",
        "http://local_proxy@127.0.0.1:41733/git/acme/widgets",
    ],
)
def test_the_repository_is_read_from_the_origin_url(remote: str) -> None:
    assert repo_slug(remote) == "acme/widgets"


class FakeGitHub:
    """Answers `gh api` calls from canned pages and records every write."""

    def __init__(self, *, stored: str | None = None, pages: dict[str, list[Any]] | None = None):
        self.stored = stored
        self.pages = pages or {}
        self.writes: list[tuple[str, str, str, str]] = []
        self.rewrite = lambda text: text

    def __call__(self, method: str, path: str, field: str | None = None, text: str = "") -> Any:
        if method != "GET":
            assert field is not None
            self.writes.append((method, path, field, text))
            self.stored = self.rewrite(text)
            return {"id": 77, "number": 7, "body": self.stored, "description": self.stored}
        route, _, query = path.partition("?")
        if route in self.pages:
            page = int(query.rpartition("page=")[2])
            return self.pages[route][page - 1] if page <= len(self.pages[route]) else []
        return {"body": self.stored, "description": self.stored}


@pytest.fixture
def local_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)


@pytest.fixture
def cloud_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")


def run(github: FakeGitHub, *argv: str) -> int:
    return main(["--repo", "acme/widgets", *argv], api=github)


def scan_pages(repo: str = "acme/widgets", **routes: list[Any]) -> dict[str, list[Any]]:
    pages: dict[str, list[Any]] = {
        f"repos/{repo}/branches": [[{"name": "dev"}, {"name": "main"}]],
        f"repos/{repo}/tags": [[]],
        f"repos/{repo}/issues": [[]],
        f"repos/{repo}/issues/comments": [[]],
        f"repos/{repo}/pulls/comments": [[]],
        f"repos/{repo}/milestones": [[]],
    }
    for route, value in routes.items():
        pages[f"repos/{repo}/{route.replace('__', '/')}"] = value
    return pages


def wrapped_page_item(html_url: str) -> dict[str, Any]:
    return {"html_url": html_url, "body": f"[a](`` {ISSUE}/1 ``)", "description": None}


@pytest.mark.usefixtures("local_session")
def test_scan_reports_each_wrapped_link_with_the_page_that_holds_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHub(
        pages=scan_pages(
            issues=[
                [{"html_url": f"{ISSUE}/1", "body": "乾淨的本文"}] * 100,
                [wrapped_page_item(f"{ISSUE}/2")],
            ],
            issues__comments=[[wrapped_page_item(f"{ISSUE}/2#issuecomment-9")]],
            milestones=[
                [
                    {
                        "html_url": "https://github.com/acme/widgets/milestone/3",
                        "description": f"範圍：[#95](` {ISSUE}/95 `)",
                    }
                ]
            ],
        )
    )

    assert run(github, "scan") == 1

    out = capsys.readouterr().out
    assert f"{ISSUE}/2: wrapped link: {ISSUE}/1" in out
    assert f"{ISSUE}/2#issuecomment-9: wrapped link: {ISSUE}/1" in out
    assert f"https://github.com/acme/widgets/milestone/3: wrapped link: {ISSUE}/95" in out
    assert "3 wrapped link(s), 0 link(s) to deleted branches" in out


@pytest.mark.usefixtures("local_session")
def test_scan_reports_links_to_branches_missing_from_the_repository(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gone = f"{BLOB}/research/aws-hosting-cost/docs/research/report.md"
    kept = f"{BLOB}/research/open-question/docs/research/draft.md"
    github = FakeGitHub(
        pages=scan_pages(
            branches=[[{"name": "dev"}, {"name": "research/open-question"}]],
            issues__comments=[
                [
                    {
                        "html_url": f"{ISSUE}/125#issuecomment-4",
                        "body": f"研究檔：[report.md]({gone})；草稿：[draft.md]({kept})",
                    }
                ]
            ],
        )
    )

    assert run(github, "scan") == 1

    out = capsys.readouterr().out
    assert f"{ISSUE}/125#issuecomment-4: link to a deleted branch: {gone}" in out
    assert kept not in out
    assert "0 wrapped link(s), 1 link(s) to deleted branches" in out


@pytest.mark.usefixtures("local_session")
def test_scan_passes_when_every_link_renders_and_resolves(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHub(
        pages=scan_pages(
            issues=[[{"html_url": f"{ISSUE}/1", "body": None}]],
            issues__comments=[
                [{"html_url": f"{ISSUE}/1#issuecomment-2", "body": f"[a]({BLOB}/dev/README.md)"}]
            ],
        )
    )

    assert run(github, "scan") == 0
    assert "no wrapped links, no links to deleted branches" in capsys.readouterr().out


@pytest.mark.usefixtures("local_session")
def test_write_spaces_the_links_and_confirms_what_github_stored(tmp_path: Any) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(f"[命名留言]({ISSUE}/590){LONG_SENTENCE}\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")

    assert run(github, "write", "--issue", "12", str(draft)) == 0

    assert github.writes == [
        (
            "PATCH",
            "repos/acme/widgets/issues/12",
            "body",
            f"[命名留言]({ISSUE}/590) {LONG_SENTENCE}\n",
        )
    ]


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("stored_as", "note"),
    [
        (lambda text: text.replace("\n\n\n", "\n\n"), "every link renders\n"),
        (lambda text: f"{text}\n\n---\n{FOOTER}", "every link renders; the footer was appended\n"),
        (lambda text: text.replace("一", "二"), "; stored text differs from what was sent\n"),
    ],
    ids=["blank-lines", "footer", "other"],
)
def test_write_says_how_the_stored_text_differs_from_the_draft(
    tmp_path: Any, capsys: pytest.CaptureFixture[str], stored_as: Any, note: str
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text("第一段。\n\n\n第二段。\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")
    github.rewrite = stored_as

    assert run(github, "write", "--issue", "12", str(draft)) == 0

    assert capsys.readouterr().out.endswith(note)


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("target", "method", "path", "field"),
    [
        (("--comment", "88"), "PATCH", "repos/acme/widgets/issues/comments/88", "body"),
        (("--new-comment-on", "12"), "POST", "repos/acme/widgets/issues/12/comments", "body"),
        (("--milestone", "7"), "PATCH", "repos/acme/widgets/milestones/7", "description"),
    ],
)
def test_write_reaches_comments_and_milestone_descriptions(
    tmp_path: Any, target: tuple[str, str], method: str, path: str, field: str
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text("短短一行。\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的內容")

    assert run(github, "write", *target, str(draft)) == 0

    assert github.writes == [(method, path, field, "短短一行。\n")]


@pytest.mark.usefixtures("local_session")
def test_write_refuses_a_url_too_long_to_save_and_writes_nothing(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(f"[候選 3]({padded_to(196)})\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")

    assert run(github, "write", "--issue", "12", str(draft)) == 1

    assert github.writes == []
    assert "150 bytes" in capsys.readouterr().err


@pytest.mark.usefixtures("local_session")
def test_write_fails_when_github_stored_a_wrapped_link(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(f"[a]({ISSUE}/1)\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")
    github.rewrite = lambda text: text.replace(f"({ISSUE}/1)", f"(`` {ISSUE}/1 ``)")

    assert run(github, "write", "--issue", "12", str(draft)) == 1

    assert f"{ISSUE}/1" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_session")
def test_a_cloud_session_will_not_add_the_footer_to_text_without_being_told(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text("維護者親手寫的本文。\n", encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")

    assert run(github, "write", "--issue", "12", str(draft)) == 1

    assert github.writes == []
    assert "--accept-footer" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_session")
@pytest.mark.parametrize("draft_text", [f"留言。\n\n---\n{FOOTER}\n", "維護者親手寫的本文。\n"])
def test_a_cloud_session_writes_text_that_ends_with_the_footer_or_accepts_it(
    tmp_path: Any, draft_text: str
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(draft_text, encoding="utf-8")
    github = FakeGitHub(stored="舊的本文")
    flags = [] if FOOTER in draft_text else ["--accept-footer"]

    assert run(github, "write", "--issue", "12", *flags, str(draft)) == 0

    assert len(github.writes) == 1


@pytest.mark.usefixtures("local_session")
def test_repair_unwraps_and_spaces_what_is_stored(capsys: pytest.CaptureFixture[str]) -> None:
    github = FakeGitHub(stored=f"稍早的那則[命名留言](`` {ISSUE}/590 ``){LONG_SENTENCE}")

    assert run(github, "repair", "--comment", "88") == 0

    assert github.writes == [
        (
            "PATCH",
            "repos/acme/widgets/issues/comments/88",
            "body",
            f"稍早的那則[命名留言]({ISSUE}/590) {LONG_SENTENCE}",
        )
    ]


@pytest.mark.usefixtures("local_session")
def test_repair_leaves_text_without_wrapped_links_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHub(stored=f"[命名留言]({ISSUE}/590){LONG_SENTENCE}")

    assert run(github, "repair", "--issue", "12") == 0

    assert github.writes == []
    assert "nothing to repair" in capsys.readouterr().out


@pytest.mark.usefixtures("local_session")
def test_prepare_prints_the_spaced_text_for_writes_the_script_does_not_make(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "pr.md"
    draft.write_text(f"[命名留言]({ISSUE}/590){LONG_SENTENCE}\n", encoding="utf-8")

    assert main(["prepare", str(draft)], api=FakeGitHub()) == 0

    assert capsys.readouterr().out == f"[命名留言]({ISSUE}/590) {LONG_SENTENCE}\n"
