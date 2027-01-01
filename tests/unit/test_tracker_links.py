"""Offline tests for scripts/tracker_links.py, which keeps links in GitHub issue text clickable.

Text written to GitHub from a Claude Code cloud session comes back with a long run of
non-whitespace text around a URL stored inside backticks, so the link no longer renders
(docs/agents/issue-tracker.md, Conventions). The GitHub API is replaced by a recording fake.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from tracker_links import (
    FOOTER,
    add_blockers,
    deleted_branch_links,
    gh_api,
    main,
    named_blockers,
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
    """Answers `gh api` calls from canned pages and issues, and records every write."""

    def __init__(
        self,
        *,
        stored: str | None = None,
        pages: dict[str, list[Any]] | None = None,
        issues: list[dict[str, Any]] | None = None,
    ):
        self.stored = stored
        self.pages = pages or {}
        self.issues = {f"repos/acme/widgets/issues/{i['number']}": i for i in issues or []}
        self.writes: list[tuple[str, str, str, str]] = []
        self.others: dict[str, Any] = {}
        self.failing: set[tuple[str, str] | tuple[str, str, int]] = set()
        self.rewrite = lambda text: text

    def __call__(
        self,
        method: str,
        path: str,
        field: str | None = None,
        text: str = "",
        others: dict[str, Any] | None = None,
    ) -> Any:
        issue_id = (others or {}).get("issue_id", 0)
        if self.failing & {(method, path), (method, path, issue_id)}:
            raise SystemExit(f"gh api {method} {path} failed: HTTP 502")
        if method != "GET":
            self.others = others or {}
            if field is None:
                [(field, value)] = self.others.items()
                self.writes.append((method, path, field, str(value)))
                return {}
            self.writes.append((method, path, field, text))
            self.stored = self.rewrite(text)
            if path in self.issues:
                self.issues[path]["body"] = self.stored
            return {
                "id": 77,
                "number": 7,
                "html_url": f"{ISSUE}/7",
                "body": self.stored,
                "description": self.stored,
            }
        if path in self.issues:
            return self.issues[path]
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


def test_a_blocked_by_section_names_the_first_issue_of_each_item() -> None:
    body = (
        "## What to build\n\n見 #588。\n\n## Blocked by\n\n"
        f"- [匯入原始回應]({ISSUE}/593)\n"
        "- #594 合併後：否則關卡會拒絕所有起點（#428），#594 也會延後。\n\n"
        "## 參考\n\n- #600\n"
    )

    assert named_blockers(body, "acme/widgets") == {593, 594}


@pytest.mark.parametrize(
    ("body", "blockers"),
    [
        ("Blocked by: #12, #34\n\n本文。", {12, 34}),
        ("## Blocked by\n\nNone (can start immediately)\n", set()),
        ("## What to build\n\n等 #12 合併。", None),
        (None, None),
    ],
    ids=["line", "none", "no-section", "empty-body"],
)
def test_blockers_are_read_only_from_a_blocked_by_line_or_section(
    body: str | None, blockers: set[int] | None
) -> None:
    assert named_blockers(body, "acme/widgets") == blockers


def ticket(number: int, **fields: Any) -> dict[str, Any]:
    return {
        "number": number,
        "html_url": f"{ISSUE}/{number}",
        "state": "open",
        "body": None,
        "labels": [],
        "milestone": None,
        "issue_dependencies_summary": {"blocked_by": 0},
        **fields,
    }


@pytest.mark.usefixtures("local_session")
def test_scan_reports_open_blockers_that_the_body_and_the_dependencies_disagree_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = "## Blocked by\n\n- #593\n- #594\n- #590\n"
    github = FakeGitHub(
        pages=scan_pages(
            issues=[
                [
                    ticket(590, state="closed"),
                    ticket(591, state="closed"),
                    ticket(593),
                    ticket(594),
                    ticket(602),
                    ticket(595, body=body, issue_dependencies_summary={"blocked_by": 2}),
                ]
            ],
            issues__595__dependencies__blocked_by=[
                [
                    {"number": 593, "state": "open"},
                    {"number": 602, "state": "open"},
                    {"number": 591, "state": "closed"},
                ]
            ],
        )
    )

    assert run(github, "scan") == 1

    out = capsys.readouterr().out
    assert f"{ISSUE}/595: Blocked by names #594, which is not a native dependency" in out
    assert f"{ISSUE}/595: native dependency #602 is not named in Blocked by" in out
    assert "#590" not in out
    assert "#591" not in out
    assert "#593" not in out
    assert "2 blocker(s) out of step" in out


@pytest.mark.usefixtures("local_session")
def test_scan_leaves_closed_tickets_and_bodies_without_a_blocked_by_section_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHub(
        pages=scan_pages(
            issues=[
                [
                    ticket(1),
                    ticket(2, body="等 #1。", issue_dependencies_summary={"blocked_by": 1}),
                    ticket(3, state="closed", body="Blocked by: #1"),
                    ticket(4, body="Blocked by: #1", pull_request={}),
                ]
            ],
        )
    )

    assert run(github, "scan") == 0


@pytest.mark.usefixtures("local_session")
def test_scan_reports_an_acceptance_issue_missing_from_its_milestone_description(
    capsys: pytest.CaptureFixture[str],
) -> None:
    acceptance = {"labels": [{"name": "ops-acceptance"}], "milestone": {"number": 7}}
    milestone = "https://github.com/acme/widgets/milestone/7"
    github = FakeGitHub(
        pages=scan_pages(
            issues=[
                [
                    ticket(602, **acceptance),
                    ticket(625, state="closed", **acceptance),
                    ticket(626, milestone={"number": 7}),
                    ticket(700, labels=[{"name": "ops-acceptance"}], milestone={"number": 8}),
                ]
            ],
            milestones=[
                [
                    {
                        "number": 7,
                        "state": "open",
                        "html_url": milestone,
                        "description": f"目標。追蹤 #588，營運驗收 [切換]({ISSUE}/602)。",
                    },
                    {
                        "number": 8,
                        "state": "closed",
                        "html_url": f"{milestone}8",
                        "description": "",
                    },
                ]
            ],
        )
    )

    assert run(github, "scan") == 1

    out = capsys.readouterr().out
    assert f"{milestone}: description does not link operational acceptance issue #625" in out
    assert "#602" not in out
    assert "#626" not in out
    assert "#700" not in out
    assert "1 acceptance issue(s) missing from a milestone description" in out


def brief_comment(issue: int, comment: int, heading: str) -> dict[str, Any]:
    return {
        "html_url": f"{ISSUE}/{issue}#issuecomment-{comment}",
        "issue_url": f"https://api.github.com/repos/acme/widgets/issues/{issue}",
        "body": f"> *This was generated by AI during triage.*\n\n{heading}\n\n內容。",
    }


@pytest.mark.usefixtures("local_session")
def test_scan_reports_an_open_ticket_with_more_than_one_agent_brief(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = FakeGitHub(
        pages=scan_pages(
            issues=[[ticket(593), ticket(594), ticket(590, state="closed")]],
            issues__comments=[
                [
                    brief_comment(593, 1, "## Agent Brief"),
                    brief_comment(593, 2, "## Agent Brief 補充（2026-12-30）"),
                    brief_comment(593, 3, "## Agent Brief 補充之二（2026-12-30）"),
                    brief_comment(594, 4, "## Agent Brief"),
                    brief_comment(594, 5, "## 審閱後的修訂（2026-12-30）"),
                    brief_comment(594, 6, "這則補充已併入 brief：不再有 ## Agent Brief 標題。"),
                    brief_comment(590, 7, "## Agent Brief"),
                    brief_comment(590, 8, "## Agent Brief 補充"),
                ]
            ],
        )
    )

    assert run(github, "scan") == 1

    out = capsys.readouterr().out
    assert f"{ISSUE}/593: 3 Agent Brief comments, the contract is one" in out
    assert f"{ISSUE}/594" not in out
    assert f"{ISSUE}/590" not in out
    assert "1 ticket(s) with more than one Agent Brief" in out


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


def test_gh_api_sends_text_from_a_file_and_types_the_other_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    gh_api("POST", "p", "body", "text", {"title": "@T", "milestone": 7, "labels": ["a", "b"]})

    [command] = calls
    assert command[:6] == ["gh", "api", "-X", "POST", "p", "-F"]
    assert command[6].startswith("body=@")
    assert command[7:] == [
        *("-f", "title=@T"),
        *("-F", "milestone=7"),
        *("-f", "labels[]=a"),
        *("-f", "labels[]=b"),
    ]


def creation_pages() -> dict[str, list[Any]]:
    return scan_pages(
        labels=[[{"name": "enhancement"}, {"name": "ops-acceptance"}]],
        milestones=[
            [
                {"number": 1, "title": "M1: 基礎"},
                {"number": 7, "title": "M12: 雲端擷取"},
                {"number": 8, "title": "M13: 候選一"},
                {"number": 9, "title": "M13: 候選二"},
            ]
        ],
    )


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("milestone", "number"), [("M12", 7), ("M1", 1), ("M12: 雲端擷取", 7), ("8", 8)]
)
def test_create_opens_the_issue_and_prints_its_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], milestone: str, number: int
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(f"[命名留言]({ISSUE}/590){LONG_SENTENCE}\n", encoding="utf-8")
    github = FakeGitHub(pages=creation_pages())
    options = ("--label", "Enhancement", "--label", "ops-acceptance", "--milestone", milestone)

    assert run(github, "create", "--title", "標題", *options, str(draft)) == 0

    assert github.writes == [
        (
            "POST",
            "repos/acme/widgets/issues",
            "body",
            f"[命名留言]({ISSUE}/590) {LONG_SENTENCE}\n",
        )
    ]
    assert github.others == {
        "title": "標題",
        "labels": ["Enhancement", "ops-acceptance"],
        "milestone": number,
    }
    assert f"created #7: {ISSUE}/7\n" in capsys.readouterr().out


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("options", "body", "problem"),
    [
        (("--milestone", "M99"), "本文。", "no open milestone matches 'M99'"),
        (("--milestone", "M13"), "本文。", "2 open milestones match 'M13'"),
        (("--label", "enhancment"), "本文。", "no such label: enhancment"),
        ((), f"[候選 3]({padded_to(196)})", "150 bytes"),
    ],
    ids=["unknown-milestone", "ambiguous-milestone", "unknown-label", "long-url"],
)
def test_create_refuses_before_opening_anything(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    options: tuple[str, ...],
    body: str,
    problem: str,
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(body, encoding="utf-8")
    github = FakeGitHub(pages=creation_pages())

    assert run(github, "create", "--title", "標題", *options, str(draft)) == 1

    assert github.writes == []
    assert problem in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_session")
def test_create_in_a_cloud_session_needs_the_footer_to_be_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text("維護者親手寫的本文。\n", encoding="utf-8")
    github = FakeGitHub(pages=creation_pages())

    assert run(github, "create", "--title", "標題", str(draft)) == 1
    assert github.writes == []
    assert "--accept-footer" in capsys.readouterr().err

    assert run(github, "create", "--title", "標題", "--accept-footer", str(draft)) == 0
    assert len(github.writes) == 1


@pytest.mark.usefixtures("local_session")
def test_create_prints_the_number_when_github_stored_a_wrapped_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(f"[a]({ISSUE}/1)\n", encoding="utf-8")
    github = FakeGitHub(pages=creation_pages())
    github.rewrite = lambda text: text.replace(f"({ISSUE}/1)", f"(`` {ISSUE}/1 ``)")

    assert run(github, "create", "--title", "標題", str(draft)) == 1

    captured = capsys.readouterr()
    assert f"created #7: {ISSUE}/7" in captured.out
    assert "1 wrapped link(s)" in captured.err


@pytest.mark.usefixtures("local_session")
def test_create_prints_the_number_when_reading_back_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text("本文。\n", encoding="utf-8")
    github = FakeGitHub(pages=creation_pages())
    github.failing = {("GET", "repos/acme/widgets/issues/7")}

    with pytest.raises(SystemExit, match="HTTP 502"):
        run(github, "create", "--title", "標題", str(draft))

    assert f"created #7: {ISSUE}/7" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Blocked by: #1, #2\n\n本文。", "Blocked by: #1, #2, #5, #6\n\n本文。"),
        ("Blocked by:\n\n本文。", "Blocked by: #5, #6\n\n本文。"),
        (
            "## Blocked by\n\n- #1（先完成）\n- #2\n\n---\n_footer_",
            "## Blocked by\n\n- #1（先完成）\n- #2\n- #5\n- #6\n\n---\n_footer_",
        ),
        (
            f"## Blocked by\n\n- [一]({ISSUE}/1)\n\n後記。\n\n## 範圍\n\n- 甲\n",
            f"## Blocked by\n\n- [一]({ISSUE}/1)\n- [[營運驗收] 五]({ISSUE}/5)\n- #6\n\n"
            "後記。\n\n## 範圍\n\n- 甲\n",
        ),
        (
            "## Blocked by\n\n* #1\n  * 說明\n\n  第二段\n\n後記。\n",
            "## Blocked by\n\n* #1\n  * 說明\n\n  第二段\n* #5\n* #6\n\n後記。\n",
        ),
        (
            "## Blocked by\n無，可立即開始\n",
            f"## Blocked by\n\n- [[營運驗收] 五]({ISSUE}/5)\n- #6\n\n無，可立即開始\n",
        ),
    ],
    ids=["line", "empty-line", "references", "links", "nested", "no-list"],
)
def test_blockers_are_added_in_the_form_the_body_uses(body: str, expected: str) -> None:
    blockers = [ticket(5, title="[營運驗收] 五"), ticket(6, title="還原 #428 的修正")]

    added = add_blockers(body, blockers, "acme/widgets")

    assert added == expected
    assert (named_blockers(added, "acme/widgets") or set()) >= {5, 6}


DEPENDENCIES = "repos/acme/widgets/issues/595/dependencies/blocked_by"


def blocking_github(body: str | None, native: tuple[int, ...] = ()) -> FakeGitHub:
    return FakeGitHub(
        pages={DEPENDENCIES: [[{"number": number, "state": "open"} for number in native]]},
        issues=[
            ticket(595, body=body),
            ticket(593, id=9593, title="匯入"),
            ticket(594, id=9594, title="排程"),
            ticket(590, id=9590, title="部署", state="closed"),
            ticket(644, id=9644, title="一個 PR", pull_request={}),
        ],
    )


@pytest.mark.usefixtures("local_session")
def test_block_sets_the_dependency_and_lists_it_in_the_body(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = blocking_github("## Blocked by\n\n- #593\n", native=(593,))

    assert run(github, "block", "595", "--by", "593", "594") == 0

    assert github.writes == [
        ("POST", DEPENDENCIES, "issue_id", "9594"),
        ("PATCH", "repos/acme/widgets/issues/595", "body", "## Blocked by\n\n- #593\n- #594\n"),
    ]
    out = capsys.readouterr().out
    assert "native dependencies: set #594; already set #593\n" in out
    assert "Blocked by in the body: added #594; already added #593\n" in out


@pytest.mark.usefixtures("local_session")
def test_block_repeated_changes_nothing() -> None:
    github = blocking_github("Blocked by: #593, #594", native=(593, 594))

    assert run(github, "block", "595", "--by", "593", "594", "594") == 0

    assert github.writes == []


@pytest.mark.usefixtures("cloud_session")
def test_block_leaves_a_body_that_does_not_list_blockers_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = blocking_github("等 #593 合併。")

    assert run(github, "block", "595", "--by", "593") == 0

    assert github.writes == [("POST", DEPENDENCIES, "issue_id", "9593")]
    assert "the body has no Blocked by" in capsys.readouterr().out


@pytest.mark.usefixtures("local_session")
def test_block_points_out_text_that_says_nothing_blocks(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = blocking_github("## Blocked by\n\n- 無，可立即開始\n")

    assert run(github, "block", "595", "--by", "593") == 0

    assert github.issues["repos/acme/widgets/issues/595"]["body"] == (
        f"## Blocked by\n\n- 無，可立即開始\n- [匯入]({ISSUE}/593)\n"
    )
    assert "still says '- 無，可立即開始'" in capsys.readouterr().out


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("blocker", "body", "problem"),
    [
        ("590", "Blocked by: #1", "#590 is closed"),
        ("595", "Blocked by: #1", "#595 cannot block itself"),
        ("644", "Blocked by: #1", "#644 is a pull request"),
        ("594", f"[a](`` {ISSUE}/1 ``)\n\nBlocked by: #1", "1 wrapped link(s)"),
    ],
    ids=["closed", "itself", "pull-request", "wrapped-body"],
)
def test_block_refuses_before_writing_anything(
    capsys: pytest.CaptureFixture[str], blocker: str, body: str, problem: str
) -> None:
    github = blocking_github(body)

    assert run(github, "block", "595", "--by", "593", blocker) == 1

    assert github.writes == []
    assert problem in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_session")
def test_block_in_a_cloud_session_needs_the_footer_to_be_accepted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = blocking_github("Blocked by: #593", native=(593,))

    assert run(github, "block", "595", "--by", "594") == 1
    assert github.writes == []
    assert "--accept-footer" in capsys.readouterr().err

    assert run(github, "block", "595", "--by", "594", "--accept-footer") == 0
    assert len(github.writes) == 2


@pytest.mark.usefixtures("local_session")
@pytest.mark.parametrize(
    ("failing", "native"),
    [
        (("POST", DEPENDENCIES, 9594), "set #593; NOT set #594"),
        (("PATCH", "repos/acme/widgets/issues/595"), "set #593, #594"),
    ],
    ids=["dependency", "body"],
)
def test_block_says_what_was_done_when_a_write_fails(
    capsys: pytest.CaptureFixture[str], failing: Any, native: str
) -> None:
    github = blocking_github("Blocked by: #1")
    github.failing = {failing}

    assert run(github, "block", "595", "--by", "593", "594") == 1

    captured = capsys.readouterr()
    assert "HTTP 502" in captured.err
    assert f"native dependencies: {native}\n" in captured.out
    assert "Blocked by in the body: NOT added #593, #594\n" in captured.out


@pytest.mark.usefixtures("local_session")
def test_block_fails_when_github_stored_a_wrapped_link(
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = blocking_github("## Blocked by\n")
    github.rewrite = lambda text: text.replace(f"({ISSUE}/593)", f"(`` {ISSUE}/593 ``)")

    assert run(github, "block", "595", "--by", "593") == 1

    captured = capsys.readouterr()
    assert "1 wrapped link(s)" in captured.err
    assert "Blocked by in the body: added #593\n" in captured.out
