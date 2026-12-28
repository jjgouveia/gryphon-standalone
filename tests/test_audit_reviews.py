"""Tests for the review trail audit.

The fixtures mirror the normalized pull shape the collector writes to
``--from-json``; nothing here calls GitHub.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_reviews  # noqa: E402
from pr_ledger import Finding, Ledger, render  # noqa: E402

REVIEWER = "jjgouveia"
HEAD = "a" * 40
REPO = "Ativos-Labs/api-celer"


def ledger_body(
    *,
    rounds: int = 1,
    head: str = HEAD,
    flag: str = "comment",
    findings: tuple[Finding, ...] = (),
) -> str:
    ledger = Ledger(head=head, base="main", round=rounds, flag=flag, findings=findings)
    return f"prosa\n\n{render(ledger)}\n"


def review(
    body: str,
    *,
    at: str = "2026-12-08T18:00:00Z",
    state: str = "COMMENTED",
    commit: str = HEAD,
    author: str = REVIEWER,
) -> dict:
    return {
        "author": author,
        "state": state,
        "submitted_at": at,
        "commit_id": commit,
        "body": body,
    }


def pull(**overrides) -> dict:
    data = {
        "repo": REPO,
        "number": 100,
        "title": "some PR",
        "state": "OPEN",
        "merged": False,
        "draft": False,
        "head": HEAD,
        "base": "main",
        "created_at": "2026-12-07T10:00:00Z",
        "requested_reviewers": [],
        "reviews": [],
        "issue_comments": [],
        "references": [],
    }
    data.update(overrides)
    return data


def kinds(result: dict) -> list[str]:
    return [issue["kind"] for issue in result["issues"]]


# --- checks --------------------------------------------------------------


def test_a_clean_reviewed_pr_has_no_gaps():
    result = audit_reviews.audit_pulls(
        [pull(reviews=[review(ledger_body(flag="approve"), state="APPROVED")])],
        reviewer=REVIEWER,
        since="2026-11-24T00:00:00Z",
    )

    assert result["issues"] == []
    assert result["reviews_checked"] == 1


def test_a_formal_review_without_a_footer_is_flagged():
    result = audit_reviews.audit_pulls(
        [pull(reviews=[review("prosa sem footer")])],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["review-without-ledger"]


def test_a_malformed_ledger_is_flagged_as_malformed():
    result = audit_reviews.audit_pulls(
        [pull(reviews=[review("prosa\n<!-- gryphon-review-state {oops} -->")])],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["malformed-ledger"]


def test_a_head_mismatch_between_commit_and_footer_is_flagged():
    body = ledger_body(head=HEAD)
    result = audit_reviews.audit_pulls(
        [pull(reviews=[review(body, commit="b" * 40)])],
        reviewer=REVIEWER,
    )

    issue = result["issues"][0]
    assert issue["kind"] == "head-mismatch"
    assert issue["commit"] == "b" * 40
    assert issue["ledger_head"] == HEAD


def test_round_numbers_with_a_hole_are_flagged():
    body1 = ledger_body(rounds=1)
    body3 = ledger_body(rounds=3)
    body4 = ledger_body(rounds=4)
    result = audit_reviews.audit_pulls(
        [
            pull(
                reviews=[
                    review(body1, at="2026-12-03T12:00:00Z"),
                    review(body3, at="2026-12-16T19:00:00Z"),
                    review(body4, at="2026-12-16T21:00:00Z"),
                ]
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["round-gap"]
    assert result["issues"][0]["missing"] == [2]


def test_review_requested_without_review_or_ledger_is_flagged():
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="OPEN",
                requested_reviewers=[REVIEWER],
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["review-requested-no-review"]


def test_a_draft_review_request_is_not_flagged():
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="OPEN",
                draft=True,
                requested_reviewers=[REVIEWER],
            )
        ],
        reviewer=REVIEWER,
    )

    assert result["issues"] == []


def test_merged_pr_with_open_medium_and_no_followup_is_flagged():
    body = ledger_body(
        flag="request-changes",
        findings=(
            Finding(id=1, status="open", sev="medium", title="lock unilateral do sanar"),
        ),
    )
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="MERGED",
                merged=True,
                reviews=[review(body, state="CHANGES_REQUESTED")],
                references=[],
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["missing-followup"]
    assert result["issues"][0]["finding"]["id"] == 1


def test_a_followup_that_cites_the_finding_id_covers_it():
    body = ledger_body(
        findings=(
            Finding(id=2, status="open", sev="medium", title="schema.yml desatualizado"),
        ),
    )
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="MERGED",
                merged=True,
                reviews=[review(body)],
                references=[
                    {
                        "number": 1779,
                        "title": "Pendencias da #1235",
                        "body": "O achado 2 segue aberto: regenerar o schema.yml.",
                        "is_pr": False,
                    }
                ],
            )
        ],
        reviewer=REVIEWER,
    )

    assert result["issues"] == []


def test_partial_followups_leave_the_uncited_finding_flagged():
    # Mirrors #1674: the issues cover achado 2 but not achado 3.
    body = ledger_body(
        findings=(
            Finding(id=2, status="open", sev="medium", title="schema.yml desatualizado"),
            Finding(
                id=3,
                status="open",
                sev="medium",
                title="Qualquer is_staff libera conta sem permissao de modelo nem host",
            ),
        ),
    )
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="MERGED",
                merged=True,
                reviews=[review(body)],
                references=[
                    {
                        "number": 1779,
                        "title": "Pendencias da #1235",
                        "body": "O achado 2 segue aberto: regenerar o schema.yml.",
                        "is_pr": False,
                    }
                ],
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["missing-followup"]
    assert result["issues"][0]["finding"]["id"] == 3


def test_a_candidate_created_before_the_review_is_not_a_followup():
    # An old issue that happens to say "achado 3" cannot cover this round.
    body = ledger_body(
        findings=(
            Finding(
                id=3,
                status="open",
                sev="medium",
                title="is_staff libera conta sem permissao de modelo",
            ),
        ),
    )
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="MERGED",
                merged=True,
                reviews=[review(body, at="2026-12-18T19:00:00Z")],
                references=[
                    {
                        "number": 793,
                        "title": "old fix",
                        "body": "fecha o achado 3 de outra revisao",
                        "created_at": "2026-12-10T10:00:00Z",
                        "is_pr": True,
                    },
                ],
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["missing-followup"]
    assert result["issues"][0]["finding"]["id"] == 3


def test_post_merge_issue_comment_with_ledger_is_the_state():
    body = ledger_body(
        flag="request-changes",
        findings=(
            Finding(id=1, status="open", sev="medium", title="escopo operacional"),
        ),
    )
    result = audit_reviews.audit_pulls(
        [
            pull(
                state="MERGED",
                merged=True,
                reviews=[],
                issue_comments=[
                    {
                        "author": REVIEWER,
                        "created_at": "2026-12-17T17:52:56Z",
                        "body": body,
                    }
                ],
            )
        ],
        reviewer=REVIEWER,
    )

    assert kinds(result) == ["missing-followup"]


def test_collect_merges_reviewed_and_requested_scopes(monkeypatch):
    queries: list[str] = []

    def fake_gh(args):
        joined = " ".join(args)
        if "search/issues" in joined:
            query = args[args.index("-f") + 1].removeprefix("q=")
            queries.append(query)
            if "reviewed-by:" in query:
                return json.dumps({"items": [{"number": 1, "title": "reviewed"}]})
            if "review-requested:" in query:
                return json.dumps(
                    {
                        "items": [
                            {"number": 1, "title": "reviewed"},
                            {"number": 2, "title": "requested"},
                        ]
                    }
                )
            return json.dumps({"items": []})
        if joined.endswith("/pulls/1") or joined.endswith("/pulls/2"):
            number = 1 if joined.endswith("/1") else 2
            return json.dumps(
                {
                    "number": number,
                    "title": f"pr {number}",
                    "state": "open",
                    "merged": False,
                    "draft": False,
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                    "requested_reviewers": [{"login": REVIEWER}],
                }
            )
        return "[]"

    monkeypatch.setattr(audit_reviews, "gh", fake_gh)

    pulls = audit_reviews.collect_repo(REPO, REVIEWER, "2026-11-24T00:00:00Z")

    assert sorted(p["number"] for p in pulls) == [1, 2]
    assert any("reviewed-by:" in query for query in queries)
    assert any("review-requested:" in query for query in queries)
    assert any("is:closed" in query for query in queries)


def test_collect_includes_issue_comment_only_reviews(monkeypatch):
    # #1638 was reviewed only via issue comment after merge, so it is not
    # under reviewed-by; the closed review-requested scope catches it.
    monkeypatch.setattr(audit_reviews, "_fetch_search", lambda *a: [])
    monkeypatch.setattr(audit_reviews, "_fetch_requested", lambda *a: [])
    monkeypatch.setattr(
        audit_reviews,
        "_fetch_closed_requested",
        lambda *a: [{"number": 1638, "title": "comment-only review"}],
    )
    monkeypatch.setattr(
        audit_reviews,
        "_collect_pull",
        lambda repo, number, item: {"number": number, "repo": repo},
    )

    pulls = audit_reviews.collect_repo(REPO, REVIEWER, "2026-11-24T00:00:00Z")

    assert [p["number"] for p in pulls] == [1638]


# --- CLI -----------------------------------------------------------------


def test_cli_from_json_reports_gaps_and_exit_one(tmp_path, capsys):
    fixture = tmp_path / "audit.json"
    fixture.write_text(
        json.dumps(
            {
                "reviewer": REVIEWER,
                "since": "2026-11-24T00:00:00Z",
                "pulls": [
                    pull(reviews=[review("sem ledger")]),
                    pull(number=101, requested_reviewers=[REVIEWER]),
                ],
            }
        ),
        encoding="utf-8",
    )

    code = audit_reviews._main(["--from-json", str(fixture), "--json"])

    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert out["counts"]["review-without-ledger"] == 1
    assert out["counts"]["review-requested-no-review"] == 1


def test_cli_from_json_clean_fixture_exits_zero(tmp_path, capsys):
    fixture = tmp_path / "audit.json"
    fixture.write_text(
        json.dumps(
            {
                "reviewer": REVIEWER,
                "pulls": [
                    pull(
                        reviews=[
                            review(
                                ledger_body(flag="approve"), state="APPROVED"
                            )
                        ]
                    )
                ],
            }
        ),
        encoding="utf-8",
    )

    code = audit_reviews._main(["--from-json", str(fixture)])

    out = capsys.readouterr().out
    assert code == 0
    assert "No gaps found." in out
