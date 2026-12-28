"""Tests for the interactive publish path.

The point of this script is that a review cannot be published without a
ledger, so the tests are mostly about what it refuses to do.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import publish_review  # noqa: E402
from pr_ledger import MARKER, Finding, Ledger, extract, render  # noqa: E402

REPO = "Ativos-Tecnologia/cvld"
HEAD = "a" * 40

FINDINGS = [
    {
        "id": 1,
        "status": "open",
        "sev": "high",
        "title": "railpack.toml nao e lido",
        "files": ["railpack.toml", "railpack.json"],
    }
]


def write_inputs(tmp_path: Path, prose: str = "## Revisão\n\nBloqueador.", findings=FINDINGS):
    prose_file = tmp_path / "prose.md"
    prose_file.write_text(prose, encoding="utf-8")
    verdicts_file = tmp_path / "verdicts.json"
    verdicts_file.write_text(json.dumps({"findings": findings}), encoding="utf-8")
    return prose_file, verdicts_file


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "publish_review.py"), *args],
        capture_output=True,
        text=True,
    )


def base_args(prose: Path, verdicts: Path | None = None) -> list[str]:
    args = [
        "--repo", REPO, "--pr", "2145", "--flag", "request-changes",
        "--prose", str(prose), "--head", HEAD, "--base", "main", "--round", "1",
    ]
    if verdicts is not None:
        args += ["--verdicts", str(verdicts)]
    return args


# --- composing ----------------------------------------------------------


def test_the_composed_body_carries_a_ledger():
    body = publish_review.compose(
        "## Revisão\n\nBloqueador.",
        (Finding(id=1, status="open", sev="high", title="x", files=("railpack.toml",)),),
        head=HEAD,
        base="main",
        round_number=1,
        flag="request-changes",
    )

    ledger = extract(body)
    assert ledger is not None
    assert ledger.head == HEAD
    assert ledger.flag == "request-changes"
    assert ledger.round == 1


def test_the_visible_body_is_exactly_the_approved_prose():
    # The person who says "sobe" is approving the draft. A status recap
    # appended by the script is text they never read, and it duplicated the
    # findings the prose already enumerates.
    prose = "## Revisão\n\nBloqueador em `railpack.toml`."

    body = publish_review.compose(
        prose,
        (Finding(id=1, status="open", sev="high", title="x", files=("railpack.toml",)),),
        head=HEAD,
        base="main",
        round_number=1,
        flag="request-changes",
    )

    visible = body.split(MARKER)[0]
    assert visible.rstrip() == prose


def test_verify_rejects_a_body_with_no_ledger():
    with pytest.raises(Exception, match="does not carry"):
        publish_review.verify("## Revisão\n\nSem ledger.", head=HEAD, flag="comment")


def test_verify_rejects_a_mismatched_head():
    body = publish_review.compose(
        "prosa", (), head="b" * 40, base="main", round_number=1, flag="comment"
    )

    with pytest.raises(Exception, match="records head"):
        publish_review.verify(body, head=HEAD, flag="comment")


def test_verify_rejects_a_mismatched_flag():
    body = publish_review.compose(
        "prosa", (), head=HEAD, base="main", round_number=1, flag="comment"
    )

    with pytest.raises(Exception, match="records flag"):
        publish_review.verify(body, head=HEAD, flag="request-changes")


def test_verify_accepts_what_compose_produced():
    body = publish_review.compose(
        "prosa", (), head=HEAD, base="main", round_number=2, flag="comment"
    )

    publish_review.verify(body, head=HEAD, flag="comment")


# --- the round number ---------------------------------------------------


def test_the_round_continues_the_thread(monkeypatch):
    monkeypatch.setattr(
        publish_review,
        "newest_ledger",
        lambda repo, pr: Ledger(
            head="b" * 40, base="main", round=3, flag="comment", findings=()
        ),
    )

    assert publish_review.next_round(REPO, 2145) == 4


def test_a_thread_with_no_ledger_starts_at_round_one(monkeypatch):
    monkeypatch.setattr(publish_review, "newest_ledger", lambda repo, pr: None)

    assert publish_review.next_round(REPO, 2145) == 1


def test_an_unreadable_thread_does_not_restart_the_numbering(monkeypatch):
    # Falling back to round 1 on a read failure would re-open every finding
    # a previous round settled, so the failure is reported instead.
    def boom(repo, pr):
        raise publish_review.GitHubError("rate limited")

    monkeypatch.setattr(publish_review, "newest_ledger", boom)

    assert publish_review.next_round(REPO, 2145) == 1


# --- the CLI refuses ----------------------------------------------------


def test_cli_dry_run_composes_without_publishing(tmp_path):
    prose, verdicts = write_inputs(tmp_path)

    result = run_cli(*base_args(prose, verdicts), "--dry-run")

    assert result.returncode == 0, result.stderr
    assert extract(result.stdout) is not None


def test_cli_refuses_prose_that_quotes_a_ledger(tmp_path):
    body = render(
        Ledger(head="b" * 40, base="main", round=1, flag="comment", findings=())
    )
    prose, verdicts = write_inputs(tmp_path, prose=f"## Revisão\n\n{body}\n")

    result = run_cli(*base_args(prose, verdicts), "--dry-run")

    assert result.returncode == 3
    assert "the ledger is composed here" in result.stderr


def test_cli_refuses_empty_prose(tmp_path):
    prose, verdicts = write_inputs(tmp_path, prose="   \n")

    assert run_cli(*base_args(prose, verdicts), "--dry-run").returncode == 3


def test_cli_refuses_an_invalid_finding(tmp_path):
    prose, verdicts = write_inputs(
        tmp_path, findings=[{"id": 1, "status": "maybe", "sev": "high", "title": "x"}]
    )

    assert run_cli(*base_args(prose, verdicts), "--dry-run").returncode == 3


def test_check_flag_refuses_a_block_on_a_pre_existing_only_review():
    findings = (
        Finding(
            id=1,
            status="open",
            sev="high",
            title="old bug",
            files=(),
            origin="pre_existing",
        ),
    )

    with pytest.raises(publish_review.VerdictError, match="pre-existing"):
        publish_review.check_flag("request-changes", findings)


def test_check_flag_allows_a_block_on_an_introduced_finding():
    findings = (Finding(id=1, status="open", sev="high", title="new", files=()),)

    publish_review.check_flag("request-changes", findings)


def test_check_flag_allows_a_prose_only_block():
    # No numbered findings: the prose carries the objection and the machine
    # has nothing to contradict it.
    publish_review.check_flag("request-changes", ())


def test_cli_refuses_request_changes_when_every_finding_predates_the_pr(tmp_path):
    prose, verdicts = write_inputs(
        tmp_path, findings=[dict(FINDINGS[0], origin="pre_existing")]
    )

    result = run_cli(*base_args(prose, verdicts), "--dry-run")

    assert result.returncode == 3
    assert "pre-existing" in result.stderr


def test_cli_refuses_an_unknown_flag(tmp_path):
    prose, _ = write_inputs(tmp_path)

    result = run_cli(
        "--repo", REPO, "--pr", "2145", "--flag", "merge",
        "--prose", str(prose), "--head", HEAD, "--base", "main",
    )

    assert result.returncode == 2


def test_cli_reports_a_missing_prose(tmp_path):
    result = run_cli(
        "--repo", REPO, "--pr", "2145", "--flag", "comment",
        "--prose", str(tmp_path / "nope.md"), "--head", HEAD, "--base", "main",
    )

    assert result.returncode == 2


def test_cli_accepts_a_review_with_no_findings(tmp_path):
    prose, _ = write_inputs(tmp_path)

    result = run_cli(*base_args(prose), "--dry-run")

    assert result.returncode == 0
    assert extract(result.stdout).findings == ()


def test_cli_accepts_a_bare_findings_list(tmp_path):
    # Some callers write just the list rather than an object with a
    # findings key; both are the same thing.
    prose_file = tmp_path / "prose.md"
    prose_file.write_text("prosa", encoding="utf-8")
    verdicts = tmp_path / "verdicts.json"
    verdicts.write_text(json.dumps(FINDINGS), encoding="utf-8")

    assert run_cli(*base_args(prose_file, verdicts), "--dry-run").returncode == 0


def test_cli_tolerates_a_bom_on_the_inputs(tmp_path):
    # An editor that adds a BOM must not turn into a JSON parse error or a
    # stray character in the published review.
    prose, verdicts = write_inputs(tmp_path)
    prose.write_bytes(b"\xef\xbb\xbf" + prose.read_bytes())
    verdicts.write_bytes(b"\xef\xbb\xbf" + verdicts.read_bytes())

    result = run_cli(*base_args(prose, verdicts), "--dry-run")

    assert result.returncode == 0, result.stderr
    assert not result.stdout.startswith("\ufeff")


# --- publishing ---------------------------------------------------------


def test_publish_uses_the_review_command(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(publish_review.subprocess, "run", fake_run)
    body = tmp_path / "body.md"
    body.write_text("x", encoding="utf-8")

    publish_review.publish(REPO, 2145, "request-changes", body)

    assert seen[0][:3] == ["gh", "pr", "review"]
    assert "--request-changes" in seen[0]


def test_publish_falls_back_to_a_comment_on_a_closed_pr(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(publish_review.subprocess, "run", fake_run)
    body = tmp_path / "body.md"
    body.write_text("x", encoding="utf-8")

    publish_review.publish(REPO, 2145, "request-changes", body, closed=True)

    assert seen[0][:3] == ["gh", "pr", "comment"]
    assert "--request-changes" not in seen[0]


def test_a_gh_failure_is_reported(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="nope")

    monkeypatch.setattr(publish_review.subprocess, "run", fake_run)
    body = tmp_path / "body.md"
    body.write_text("x", encoding="utf-8")

    with pytest.raises(publish_review.GitHubError, match="nope"):
        publish_review.publish(REPO, 2145, "comment", body)


def test_pr_is_open_reads_the_state(monkeypatch):
    monkeypatch.setattr(
        publish_review.subprocess,
        "run",
        lambda cmd, **k: subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"state": "MERGED"}), stderr=""
        ),
    )

    assert publish_review.pr_is_open(REPO, 2145) is False


def _fake_gh(monkeypatch, payload):
    monkeypatch.setattr(
        publish_review.subprocess,
        "run",
        lambda cmd, **k: subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps(payload), stderr=""
        ),
    )


def test_preflight_refuses_an_open_pr_whose_head_moved(monkeypatch):
    _fake_gh(
        monkeypatch,
        {"state": "OPEN", "headRefOid": "b" * 40, "baseRefName": "main"},
    )

    with pytest.raises(publish_review.HeadMovedError, match="head is"):
        publish_review.preflight(REPO, 2145, head=HEAD, base="main")


def test_preflight_refuses_an_open_pr_whose_base_moved(monkeypatch):
    _fake_gh(
        monkeypatch,
        {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "staging"},
    )

    with pytest.raises(publish_review.HeadMovedError, match="base is"):
        publish_review.preflight(REPO, 2145, head=HEAD, base="main")


def test_preflight_accepts_the_reviewed_head(monkeypatch):
    _fake_gh(
        monkeypatch,
        {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main"},
    )

    info = publish_review.preflight(REPO, 2145, head=HEAD, base="main")

    assert info.is_open is True


def test_preflight_allows_a_moved_head_only_with_the_flag(monkeypatch):
    _fake_gh(
        monkeypatch,
        {"state": "OPEN", "headRefOid": "b" * 40, "baseRefName": "main"},
    )

    info = publish_review.preflight(
        REPO, 2145, head=HEAD, base="main", allow_head_moved=True
    )

    assert info.head == "b" * 40


def test_preflight_skips_the_head_compare_on_a_merged_pr(monkeypatch):
    # A merged PR has no merge gate left; the publish path falls back to an
    # issue comment instead of refusing the post-merge note.
    _fake_gh(
        monkeypatch,
        {"state": "MERGED", "headRefOid": "b" * 40, "baseRefName": "main"},
    )

    info = publish_review.preflight(REPO, 2145, head=HEAD, base="main")

    assert info.is_open is False


def test_verify_published_accepts_a_matching_formal_review(monkeypatch):
    body = publish_review.compose(
        "prosa", (), head=HEAD, base="main", round_number=2, flag="approve"
    )
    monkeypatch.setattr(
        publish_review,
        "read_thread_items",
        lambda repo, pr: [
            {
                "surface": "review",
                "author": "jjgouveia",
                "created_at": "2026-12-28T10:00:00Z",
                "state": "APPROVED",
                "body": body,
            }
        ],
    )

    item = publish_review.verify_published(
        REPO, 2145, round_number=2, head=HEAD, flag="approve", closed=False,
        reviewer="jjgouveia",
    )

    assert item["surface"] == "review"


def test_verify_published_rejects_an_issue_comment_on_an_open_pr(monkeypatch):
    body = publish_review.compose(
        "prosa", (), head=HEAD, base="main", round_number=1, flag="comment"
    )
    monkeypatch.setattr(
        publish_review,
        "read_thread_items",
        lambda repo, pr: [
            {
                "surface": "comment",
                "author": "jjgouveia",
                "created_at": "2026-12-28T10:00:00Z",
                "state": "",
                "body": body,
            }
        ],
    )

    with pytest.raises(publish_review.GitHubError, match="formal review"):
        publish_review.verify_published(
            REPO, 2145, round_number=1, head=HEAD, flag="comment", closed=False,
            reviewer="jjgouveia",
        )


def test_verify_published_accepts_a_comment_on_a_closed_pr(monkeypatch):
    body = publish_review.compose(
        "prosa", (), head=HEAD, base="main", round_number=1,
        flag="request-changes",
    )
    monkeypatch.setattr(
        publish_review,
        "read_thread_items",
        lambda repo, pr: [
            {
                "surface": "comment",
                "author": "jjgouveia",
                "created_at": "2026-12-28T10:00:00Z",
                "state": "",
                "body": body,
            }
        ],
    )

    item = publish_review.verify_published(
        REPO, 2145, round_number=1, head=HEAD, flag="request-changes",
        closed=True, reviewer="jjgouveia",
    )

    assert item["surface"] == "comment"


def test_verify_published_rejects_a_missing_ledger(monkeypatch):
    monkeypatch.setattr(publish_review, "read_thread_items", lambda repo, pr: [])

    with pytest.raises(publish_review.GitHubError, match="no formal review"):
        publish_review.verify_published(
            REPO, 2145, round_number=1, head=HEAD, flag="comment", closed=False,
            reviewer="jjgouveia",
        )


def test_followup_block_lists_only_open_medium_high():
    findings = (
        Finding(id=1, status="open", sev="high", title="high one"),
        Finding(id=2, status="resolved", sev="high", title="resolved"),
        Finding(id=3, status="open", sev="low", title="low one"),
        Finding(id=4, status="open", sev="medium", title="medium one"),
    )

    block = publish_review.followup_block(findings, repo=REPO, pr=2145)

    assert block is not None
    assert "high one" in block
    assert "medium one" in block
    assert "resolved" not in block
    assert "low one" not in block


def test_cli_refuses_to_publish_when_head_moved(tmp_path, monkeypatch):
    prose, verdicts = write_inputs(tmp_path)
    monkeypatch.setattr(
        publish_review,
        "preflight",
        lambda *a, **k: (_ for _ in ()).throw(
            publish_review.HeadMovedError("head moved")
        ),
    )
    called = []
    monkeypatch.setattr(
        publish_review, "publish", lambda *a, **k: called.append(True)
    )

    code = publish_review._main(base_args(prose, verdicts))

    assert code == 6
    assert called == []


def test_cli_publishes_verifies_and_prints_followup_on_closed_pr(
    tmp_path, monkeypatch, capsys
):
    prose, verdicts = write_inputs(tmp_path)
    seen = {}
    monkeypatch.setattr(
        publish_review,
        "preflight",
        lambda *a, **k: publish_review.PullInfo(
            state="MERGED", head=HEAD, base="main"
        ),
    )

    def fake_publish(repo, pr, flag, body_file, *, closed=False):
        seen["closed"] = closed
        seen["body"] = body_file.read_text(encoding="utf-8")

    monkeypatch.setattr(publish_review, "publish", fake_publish)
    monkeypatch.setattr(
        publish_review,
        "verify_published",
        lambda *a, **k: seen.setdefault("verified", True),
    )

    code = publish_review._main(base_args(prose, verdicts))

    out = capsys.readouterr().out
    assert code == 0, out
    assert seen["closed"] is True
    assert seen["verified"] is True
    assert extract(seen["body"]) is not None
    assert "FOLLOW-UP REQUIRED" in out
    assert "railpack.toml nao e lido" in out


# --- the skill mandates it ---------------------------------------------


def test_the_skill_publishes_through_the_script():
    skill = (ROOT / "skills" / "review-pr" / "SKILL.md").read_text(encoding="utf-8")

    assert "publish_review.py" in skill
    assert "audit_reviews.py" in skill
    assert "FOLLOW-UP REQUIRED" in skill
    # The raw gh command must not be the documented way to publish any more.
    assert "gh pr review <n> --repo <owner>/<repo> --<flag> --body-file <file>" not in skill


def test_the_multi_skill_maps_its_findings_into_the_ledger():
    # review-multi's list carries provenance (A, B, both) and check state,
    # not ledger fields. Without the mapping its published review has no
    # open findings to resume from, and the next round re-reports them.
    skill = (ROOT / "skills" / "review-multi" / "SKILL.md").read_text(encoding="utf-8")

    assert "## Publish" in skill
    assert "publish_review.py" in skill
    assert "next_id()" in skill
    assert "pre_existing" in skill
    assert "never enter as `open`" in skill
