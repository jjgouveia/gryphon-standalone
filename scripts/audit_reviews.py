#!/usr/bin/env python3
"""Audit published review-pr rounds for gaps the watcher cannot see.

The ledger guards a single round. This script checks the trail the rounds
leave behind, across the repositories a reviewer works in:

* a formal review without the ``gryphon-review-state`` footer;
* a footer head that differs from the commit GitHub attached the review to;
* round numbers with holes (1, 3, 4), which mean a round skipped the thread;
* a PR with ``review_requested`` for the reviewer and no review or ledger;
* a merged/closed PR whose newest ledger still has open medium/high findings
  with no follow-up issue or PR that cites them.

The last check is a heuristic on purpose: it looks at issues and PRs that
cross-reference the PR and accepts either an explicit finding id (``achado 2``
in the Ativos-Labs issue convention) or strong title-token overlap. A finding
with no candidate is reported; the report is for a human to confirm, not a
merge gate by itself.

    python scripts/audit_reviews.py \
        --repo Ativos-Labs/api-celer,Ativos-Labs/front-celer,Ativos-Labs/julia-back-end \
        --since 2026-11-24T00:00:00Z

    # replay a saved collector output without touching GitHub
    python scripts/audit_reviews.py --from-json audit.json

Exit codes:
    0  no gaps found
    1  gaps found (the list is on stdout)
    2  a repository could not be queried
    3  the arguments or the input file were not usable
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).parent))

from pr_ledger import Finding, Ledger, LedgerError, extract
from pr_watch import GitHubError, gh

logger = logging.getLogger("audit_reviews")

DEFAULT_REPOS = (
    "Ativos-Labs/api-celer",
    "Ativos-Labs/front-celer",
    "Ativos-Labs/julia-back-end",
)
HARD_KINDS = (
    "review-without-ledger",
    "malformed-ledger",
    "head-mismatch",
    "round-gap",
    "review-requested-no-review",
    "missing-followup",
)

# Words that carry no finding identity. The overlap fallback would otherwise
# match every issue in a repository that repeats "conta" or "admin".
STOPWORDS = {
    "para", "como", "quando", "onde", "entre", "sobre", "deve", "pode",
    "sem", "com", "que", "uma", "dos", "das", "nos", "nas", "por", "pelo",
    "pela", "seu", "sua", "mais", "menos", "nao", "nem", "tambem", "todo",
    "toda", "ser", "esta", "estao", "apos", "antes", "ate", "cada", "outro",
    "outra", "mesmo", "mesma", "foi", "sao", "tem", "isso", "isto", "aqui",
    "then", "than", "with", "that", "this", "from", "into", "when", "where",
    "which", "still", "after", "before", "without", "does", "have", "been",
}
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _author(value: Any) -> str:
    """Accept either a login string or the GitHub ``user: {login}`` shape."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("login") or "")
    return ""


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in _TOKEN_RE.findall(text.lower())
        if len(token) >= 5 and token not in STOPWORDS and not token.isdigit()
    }


def _cites_finding(candidate: dict[str, Any], finding_id: int) -> bool:
    blob = f"{candidate.get('title') or ''}\n{candidate.get('body') or ''}".lower()
    return bool(
        re.search(rf"\bachado\s*#?\s*{finding_id}\b", blob)
        or re.search(rf"\bfinding\s*#?\s*{finding_id}\b", blob)
    )


def _candidate_covers(candidate: dict[str, Any], finding: Finding) -> bool:
    if _cites_finding(candidate, finding.id):
        return True
    wanted = _tokens(finding.title)
    if not wanted:
        return False
    text = f"{candidate.get('title') or ''} {candidate.get('body') or ''}"
    overlap = len(wanted & _tokens(text))
    return overlap / len(wanted) >= 0.5


def _ledger_entries(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """Every review/comment on the PR that carries a ledger, oldest first."""
    entries: list[dict[str, Any]] = []
    for review in pull.get("reviews", []):
        body = review.get("body") or ""
        try:
            ledger = extract(body)
        except LedgerError:
            ledger = None
        entries.append(
            {
                "surface": "review",
                "at": str(review.get("submitted_at") or ""),
                "author": _author(review.get("author") or review.get("user")),
                "state": str(review.get("state") or ""),
                "commit_id": str(review.get("commit_id") or ""),
                "body": body,
                "ledger": ledger,
            }
        )
    for comment in pull.get("issue_comments", []):
        body = comment.get("body") or ""
        try:
            ledger = extract(body)
        except LedgerError:
            ledger = None
        entries.append(
            {
                "surface": "comment",
                "at": str(comment.get("created_at") or ""),
                "author": _author(comment.get("author") or comment.get("user")),
                "state": "",
                "commit_id": "",
                "body": body,
                "ledger": ledger,
            }
        )
    entries.sort(key=lambda entry: entry["at"])
    return entries


def _requested(pull: dict[str, Any], reviewer: str) -> bool:
    requested = pull.get("requested_reviewers") or []
    for entry in requested:
        login = _author(entry)
        if login.lower() == reviewer.lower():
            return True
    return False


def _pr_open(pull: dict[str, Any]) -> bool:
    state = str(pull.get("state") or "").upper()
    if pull.get("merged"):
        return False
    return state in ("OPEN", "OPENED")


def _issue_base(pull: dict[str, Any]) -> dict[str, Any]:
    return {
        "repo": pull.get("repo") or "",
        "pr": pull.get("number"),
        "title": pull.get("title") or "",
    }


def audit_pulls(
    pulls: Iterable[dict[str, Any]],
    *,
    reviewer: str,
    since: str | None = None,
) -> dict[str, Any]:
    """Return ``{"issues": [...], "counts": {...}, ...}`` for the given pulls."""
    listed = list(pulls)
    issues: list[dict[str, Any]] = []
    checked_reviews = 0

    for pull in listed:
        entries = _ledger_entries(pull)
        reviewer_entries = [
            entry for entry in entries if entry["author"].lower() == reviewer.lower()
        ]
        in_window = [
            entry for entry in reviewer_entries if since is None or entry["at"] >= since
        ]
        ledger_entries = [entry for entry in entries if entry["ledger"] is not None]
        base = _issue_base(pull)

        # 1. Formal reviews in the window must carry a readable ledger.
        for entry in in_window:
            if entry["surface"] != "review":
                continue
            checked_reviews += 1
            if not entry["body"]:
                continue
            if entry["ledger"] is None:
                if "gryphon-review-state" in entry["body"]:
                    issues.append(
                        {
                            **base,
                            "kind": "malformed-ledger",
                            "at": entry["at"],
                            "review_state": entry["state"],
                            "commit": entry["commit_id"],
                        }
                    )
                else:
                    issues.append(
                        {
                            **base,
                            "kind": "review-without-ledger",
                            "at": entry["at"],
                            "review_state": entry["state"],
                            "commit": entry["commit_id"],
                        }
                    )

        # 2. A ledger whose head differs from the commit GitHub attached.
        for entry in in_window:
            ledger: Ledger | None = entry["ledger"]
            if entry["surface"] != "review" or ledger is None:
                continue
            if entry["commit_id"] and entry["commit_id"].lower() != ledger.head.lower():
                issues.append(
                    {
                        **base,
                        "kind": "head-mismatch",
                        "at": entry["at"],
                        "review_state": entry["state"],
                        "commit": entry["commit_id"],
                        "ledger_head": ledger.head,
                        "round": ledger.round,
                    }
                )

        # 3. Round numbers across the thread must be contiguous from 1.
        rounds = sorted({entry["ledger"].round for entry in ledger_entries})
        if rounds:
            missing = [n for n in range(1, rounds[-1] + 1) if n not in rounds]
            if missing:
                issues.append(
                    {
                        **base,
                        "kind": "round-gap",
                        "rounds": rounds,
                        "missing": missing,
                    }
                )

        # 4. An open, non-draft PR asking for the reviewer with no trace yet.
        if (
            _pr_open(pull)
            and not pull.get("draft")
            and _requested(pull, reviewer)
            and not reviewer_entries
            and not ledger_entries
        ):
            issues.append(
                {
                    **base,
                    "kind": "review-requested-no-review",
                    "created_at": pull.get("created_at") or "",
                }
            )

        # 5. Merged/closed PR with open MED/HIGH and no covering follow-up.
        if not _pr_open(pull) and ledger_entries:
            newest = ledger_entries[-1]["ledger"]
            newest_at = ledger_entries[-1]["at"]
            pending = [
                finding
                for finding in newest.findings
                if finding.is_open and finding.sev in ("high", "medium")
            ]
            # An issue that predates the review cannot be its follow-up, even
            # when it happens to say "achado 3" about some other round.
            candidates = [
                candidate
                for candidate in (pull.get("references") or [])
                if not candidate.get("created_at")
                or not newest_at
                or str(candidate.get("created_at")) >= newest_at
            ]
            for finding in pending:
                covering = [
                    candidate
                    for candidate in candidates
                    if _candidate_covers(candidate, finding)
                ]
                if not covering:
                    issues.append(
                        {
                            **base,
                            "kind": "missing-followup",
                            "round": newest.round,
                            "finding": {
                                "id": finding.id,
                                "sev": finding.sev,
                                "origin": finding.origin,
                                "title": finding.title,
                                "files": list(finding.files),
                            },
                            "candidate_refs": [
                                {
                                    "number": candidate.get("number"),
                                    "title": candidate.get("title") or "",
                                    "is_pr": bool(candidate.get("is_pr")),
                                }
                                for candidate in candidates
                            ],
                        }
                    )

    counts: dict[str, int] = {kind: 0 for kind in HARD_KINDS}
    for issue in issues:
        counts[issue["kind"]] = counts.get(issue["kind"], 0) + 1
    return {
        "reviewer": reviewer,
        "since": since,
        "prs": len(listed),
        "reviews_checked": checked_reviews,
        "counts": counts,
        "issues": issues,
    }


# --- live collection -----------------------------------------------------


def _search(repo: str, query: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, 11):
        raw = gh(
            [
                "api",
                "search/issues",
                "-X",
                "GET",
                "-f",
                f"q={query}",
                "-f",
                "per_page=100",
                "-f",
                f"page={page}",
            ]
        )
        payload = json.loads(raw)
        batch = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            raise GitHubError(f"search for {repo} returned no items list")
        items.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
    return items


def _fetch_search(repo: str, reviewer: str, since: str) -> list[dict[str, Any]]:
    """PRs the reviewer reviewed (has a review in the search index)."""
    query = f"repo:{repo} is:pr reviewed-by:{reviewer} updated:>={since}"
    return _search(repo, query)


def _fetch_requested(repo: str, reviewer: str) -> list[dict[str, Any]]:
    """Open PRs asking for the reviewer, reviewed or not."""
    query = f"repo:{repo} is:pr is:open review-requested:{reviewer}"
    return _search(repo, query)


def _fetch_closed_requested(
    repo: str, reviewer: str, since: str
) -> list[dict[str, Any]]:
    """Closed/merged PRs that still list the reviewer as requested.

    Catches a review published only as an issue comment after merge (e.g.
    #1638): GitHub's ``reviewed-by:`` does not index conversation comments,
    and open-only ``review-requested:`` drops the PR once it closes.
    """
    query = (
        f"repo:{repo} is:pr is:closed review-requested:{reviewer} "
        f"updated:>={since}"
    )
    return _search(repo, query)


def _get_json(repo: str, path: str, *, paginate: bool = False) -> Any:
    args = ["api", f"repos/{repo}/{path}"]
    if paginate:
        args.append("--paginate")
    try:
        return json.loads(gh(args))
    except json.JSONDecodeError as exc:
        raise GitHubError(f"could not parse repos/{repo}/{path}: {exc}") from exc


def _normalize_reviews(raw: Any) -> list[dict[str, Any]]:
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "author": _author(item.get("user")),
                "state": item.get("state") or "",
                "submitted_at": item.get("submitted_at") or "",
                "commit_id": item.get("commit_id") or "",
                "body": item.get("body") or "",
            }
        )
    return out


def _normalize_comments(raw: Any) -> list[dict[str, Any]]:
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "author": _author(item.get("user")),
                "created_at": item.get("created_at") or "",
                "body": item.get("body") or "",
            }
        )
    return out


def _references(repo: str, number: int, *, self_number: int | None = None) -> list[dict[str, Any]]:
    """Issues/PRs that cross-reference this PR (follow-up candidates)."""
    raw = _get_json(repo, f"issues/{number}/timeline", paginate=True)
    if not isinstance(raw, list):
        return []
    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for event in raw:
        if not isinstance(event, dict) or event.get("event") != "cross-referenced":
            continue
        source = event.get("source")
        issue = source.get("issue") if isinstance(source, dict) else None
        if not isinstance(issue, dict):
            continue
        ref_number = issue.get("number")
        if not isinstance(ref_number, int) or ref_number in seen:
            continue
        if self_number is not None and ref_number == self_number:
            continue
        seen.add(ref_number)
        out.append(
            {
                "number": ref_number,
                "title": issue.get("title") or "",
                "body": issue.get("body") or "",
                "created_at": issue.get("created_at") or "",
                "is_pr": issue.get("pull_request") is not None,
            }
        )
    return out


def _collect_pull(
    repo: str, number: int, item: dict[str, Any]
) -> dict[str, Any] | None:
    pr = _get_json(repo, f"pulls/{number}")
    if not isinstance(pr, dict):
        return None
    requested = [_author(entry) for entry in (pr.get("requested_reviewers") or [])]
    reviews = _normalize_reviews(
        _get_json(repo, f"pulls/{number}/reviews", paginate=True)
    )
    comments = _normalize_comments(
        _get_json(repo, f"issues/{number}/comments", paginate=True)
    )
    pull = {
        "repo": repo,
        "number": number,
        "title": pr.get("title") or item.get("title") or "",
        "state": str(pr.get("state") or "").upper(),
        "merged": bool(pr.get("merged") or pr.get("merged_at")),
        "draft": bool(pr.get("draft")),
        "head": ((pr.get("head") or {}).get("sha") or ""),
        "base": ((pr.get("base") or {}).get("ref") or ""),
        "created_at": pr.get("created_at") or item.get("created_at") or "",
        "requested_reviewers": requested,
        "reviews": reviews,
        "issue_comments": comments,
        "references": [],
    }
    # Only closed/merged PRs with open MED/HIGH need the timeline read;
    # it is the most expensive call and the other checks do not use it.
    if not _pr_open(pull):
        entries = _ledger_entries(pull)
        entry = entries[-1] if entries else None
        if entry and entry["ledger"] is not None and any(
            f.is_open and f.sev in ("high", "medium")
            for f in entry["ledger"].findings
        ):
            pull["references"] = _references(repo, number, self_number=number)
    return pull


def collect_repo(repo: str, reviewer: str, since: str) -> list[dict[str, Any]]:
    # Three scopes: PRs already reviewed (re-review trail), open PRs asking
    # for the reviewer (a lost review_requested event), and closed/merged PRs
    # still listing the request (the issue-comment-only review fallback).
    scoped = (
        _fetch_search(repo, reviewer, since)
        + _fetch_requested(repo, reviewer)
        + _fetch_closed_requested(repo, reviewer, since)
    )
    unique: dict[int, dict[str, Any]] = {}
    for item in scoped:
        number = item.get("number")
        if isinstance(number, int) and number not in unique:
            unique[number] = item
    # Each PR costs three or four gh processes; a handful in parallel keeps
    # a three-repo audit to a couple of minutes instead of a coffee break.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(_collect_pull, repo, number, item)
            for number, item in unique.items()
        ]
        pulls = [future.result() for future in futures]
    return [pull for pull in pulls if pull is not None]


def collect(repos: Iterable[str], reviewer: str, since: str) -> list[dict[str, Any]]:
    pulls: list[dict[str, Any]] = []
    for repo in repos:
        pulls.extend(collect_repo(repo, reviewer, since))
    return pulls


# --- rendering -----------------------------------------------------------


def render(result: dict[str, Any]) -> str:
    counts = result["counts"]
    lines = [
        f"Audit {result['reviewer']} since {result['since'] or 'all'}: "
        f"{result['prs']} PR(s), {result['reviews_checked']} formal review(s) checked",
        "Counts: "
        + ", ".join(f"{kind}={counts.get(kind, 0)}" for kind in HARD_KINDS),
    ]
    issues = result.get("issues") or []
    if not issues:
        lines.append("No gaps found.")
        return "\n".join(lines) + "\n"
    for issue in issues:
        head = f"- [{issue['kind']}] {issue['repo']}#{issue['pr']}"
        if issue["kind"] == "head-mismatch":
            head += (
                f" review commit {issue['commit'][:10]} != ledger head "
                f"{issue['ledger_head'][:10]} (round {issue['round']})"
            )
        elif issue["kind"] == "round-gap":
            head += f" rounds {issue['rounds']} missing {issue['missing']}"
        elif issue["kind"] in ("review-without-ledger", "malformed-ledger"):
            head += f" review {issue['at']} ({issue['review_state']})"
        elif issue["kind"] == "missing-followup":
            finding = issue["finding"]
            head += (
                f" open {finding['sev'].upper()} finding #{finding['id']} "
                f"({finding['origin']}): {finding['title']}"
            )
            refs = issue.get("candidate_refs") or []
            if refs:
                head += " | candidate refs: " + ", ".join(
                    f"#{ref['number']}" for ref in refs
                )
        lines.append(head)
    return "\n".join(lines) + "\n"


def _configure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass


def _default_since() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(
        description="Audit published review-pr rounds for silent gaps."
    )
    parser.add_argument(
        "--repo",
        default=",".join(DEFAULT_REPOS),
        help="owner/name, or several separated by commas",
    )
    parser.add_argument("--reviewer", help="Reviewer login (default: authenticated gh user)")
    parser.add_argument(
        "--since",
        default=None,
        help="ISO timestamp for the review window (default: last 30 days)",
    )
    parser.add_argument(
        "--from-json",
        type=Path,
        help="Read normalized pulls from a JSON file instead of querying GitHub",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    since = args.since or _default_since()
    reviewer = args.reviewer
    try:
        if args.from_json is not None:
            raw = json.loads(args.from_json.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                pulls = raw.get("pulls")
                reviewer = reviewer or raw.get("reviewer")
                since = args.since or raw.get("since") or since
            else:
                pulls = raw
            if not isinstance(pulls, list):
                logger.error("--from-json must hold a list of pulls or {pulls: [...]}")
                return 3
            if not reviewer:
                logger.error("--from-json needs --reviewer or a reviewer field")
                return 3
        else:
            if not reviewer:
                reviewer = gh(["api", "user", "--jq", ".login"]).strip()
            repos = [part.strip() for part in args.repo.split(",") if part.strip()]
            pulls = collect(repos, reviewer, since)
    except OSError as exc:
        logger.error("could not read %s: %s", args.from_json, exc)
        return 3
    except json.JSONDecodeError as exc:
        logger.error("invalid JSON: %s", exc)
        return 3
    except GitHubError as exc:
        logger.error("%s", exc)
        return 2

    result = audit_pulls(pulls, reviewer=reviewer, since=since)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result), end="")
    return 1 if any(result["counts"].get(kind, 0) for kind in HARD_KINDS) else 0


if __name__ == "__main__":
    sys.exit(_main())
