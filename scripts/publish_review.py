#!/usr/bin/env python3
"""Publish a review, with the ledger it needs to be resumable.

This is the interactive publish path, and it exists because the ledger was
optional in practice. The skill says every published review carries one,
but a review written by hand and posted with ``gh pr review`` has none — and
nothing complains. The watcher then has nothing to resume from, and the loop
dies quietly on exactly the reviews a human cared enough to write.

So the publish path composes the body itself: it takes the prose and the
findings, renders the ledger, and refuses to publish a body it cannot read
back. There is no flag to skip the ledger, because the failure it prevents
is invisible at the moment it happens.

    python scripts/publish_review.py \
        --repo Ativos-Tecnologia/cvld --pr 2145 \
        --flag request-changes \
        --prose prose.md --verdicts verdicts.json \
        --head <sha> --base main

The round number is derived from the ledger already in the thread, so a
re-review continues the numbering instead of restarting it. ``verdicts.json``
carries only ``findings``; the flag is a command-line argument because a
human picks it, and the policy that constrains it belongs to the unattended
path rather than here.

Exit codes:
    0  published
    2  an input file could not be read
    3  the prose or the findings did not satisfy the contract
    4  the composed body does not carry the ledger it should
    5  gh refused to publish, or the published review could not be read back
    6  the PR head or base moved since the reviewed head (preflight refused)
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from pr_ledger import MARKER, Finding, Ledger, LedgerError, extract, render
from pr_watch import GitHubError, newest_ledger
from round_artifact import VerdictError, parse_findings

logger = logging.getLogger("publish_review")

FLAGS = ("comment", "request-changes", "approve")
PROSE_LIMIT = 40000
REVIEW_STATE = {
    "approve": "APPROVED",
    "request-changes": "CHANGES_REQUESTED",
    "comment": "COMMENTED",
}


class HeadMovedError(GitHubError):
    """The open PR no longer points at the head or base this review verified."""


@dataclass(frozen=True)
class PullInfo:
    state: str
    head: str
    base: str

    @property
    def is_open(self) -> bool:
        return self.state.upper() == "OPEN"


def check_flag(flag: str, findings: tuple[Finding, ...]) -> None:
    """Refuse a merge gate that no finding introduced by this diff justifies.

    ``--request-changes`` tells the author something must change before
    merging. A ``pre_existing`` finding is not theirs to change: it belongs
    in a follow-up issue. Publishing the block anyway is the failure the
    origin field exists to prevent, and the interactive path has no other
    guard — the unattended one goes through ``pr_watch.escalate``.
    """
    if flag != "request-changes" or not findings:
        return
    if any(f.is_open and not f.is_pre_existing for f in findings):
        return
    raise VerdictError(
        "refusing --request-changes: no open finding was introduced by this "
        "diff. A pre-existing bug belongs in a follow-up issue, not in this "
        "merge gate."
    )


def next_round(repo: str, pr: int) -> int:
    """The round this review is, continuing the thread's numbering.

    Round 1 when the thread has no ledger. Otherwise the previous round
    plus one: renumbering from 1 would re-open every finding a previous
    round already settled.
    """
    try:
        previous = newest_ledger(repo, pr)
    except GitHubError as exc:
        logger.warning("could not read the thread for %s#%s: %s", repo, pr, exc)
        return 1
    return previous.round + 1 if previous is not None else 1


def compose(
    prose: str,
    findings,
    *,
    head: str,
    base: str,
    round_number: int,
    flag: str,
    self_review: bool = False,
) -> str:
    """The published body: the prose the human approved, then the ledger.

    Unlike the unattended path, the interactive review's prose already
    enumerates the findings for a human. ``render_round_body``'s status
    recap would duplicate them, and in a review written in another language
    it would also append machine lines the author never wrote. The ledger is
    the only thing added, and it is invisible.

    Keeping the visible body byte-identical to the approved draft is the
    point: the person who says "sobe" is approving exactly what lands.
    """
    ledger = Ledger(
        head=head,
        base=base,
        round=round_number,
        flag=flag,
        findings=tuple(findings),
        self_review=self_review,
    )
    return f"{prose.rstrip()}\n\n{render(ledger)}\n"


def verify(body: str, *, head: str, flag: str, self_review: bool = False) -> None:
    """Refuse a body that cannot be read back as the ledger it claims.

    The round-trip is the whole guard: a body that does not parse would end
    the loop at the next round, and it would do so silently, long after the
    person who published it stopped looking.
    """
    try:
        recovered = extract(body)
    except LedgerError as exc:
        raise LedgerError(f"the composed body does not carry a readable ledger: {exc}") from exc
    if recovered is None:
        raise LedgerError("the composed body does not carry a state ledger")
    if recovered.head != head:
        raise LedgerError(
            f"the ledger records head {recovered.head[:8]} but this review is for {head[:8]}"
        )
    if recovered.flag != flag:
        raise LedgerError(
            f"the ledger records flag {recovered.flag!r} but this review publishes {flag!r}"
        )
    if recovered.self_review != self_review:
        raise LedgerError(
            f"the ledger records self_review={recovered.self_review} "
            f"but this review declares {self_review}"
        )


def publish(repo: str, pr: int, flag: str, body_file: Path, *, closed: bool = False) -> None:
    """Post the review, or a comment when the PR cannot take one."""
    command = ["gh", "pr", "review", str(pr), "--repo", repo, "--body-file", str(body_file)]
    if closed:
        command = ["gh", "pr", "comment", str(pr), "--repo", repo, "--body-file", str(body_file)]
    else:
        command.append(f"--{flag}")

    done = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if done.returncode != 0:
        raise GitHubError(done.stderr.strip() or f"gh exited {done.returncode}")


def _gh(args: list[str]) -> str:
    """Run one read-only ``gh`` call and return stdout."""
    done = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode != 0:
        raise GitHubError(done.stderr.strip() or f"gh exited {done.returncode}")
    return done.stdout or ""


def pr_details(repo: str, pr: int) -> PullInfo:
    """The PR's state plus the head and base it points at right now."""
    raw = _gh(
        [
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "state,headRefOid,baseRefName",
        ]
    )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GitHubError(f"could not read the PR state: {exc}") from exc
    if not isinstance(data, dict):
        raise GitHubError("gh did not return a PR object")
    return PullInfo(
        state=str(data.get("state") or ""),
        head=str(data.get("headRefOid") or ""),
        base=str(data.get("baseRefName") or ""),
    )


def pr_is_open(repo: str, pr: int) -> bool:
    return pr_details(repo, pr).is_open


def preflight(
    repo: str,
    pr: int,
    *,
    head: str,
    base: str,
    allow_head_moved: bool = False,
) -> PullInfo:
    """Refuse an open PR whose refs no longer match the reviewed head.

    A review is attached by GitHub to whatever head the PR has when it is
    submitted. If the author pushed during the review, the footer would
    claim one SHA while GitHub records another — the mismatch this check
    exists to stop. A merged or closed PR has no merge gate left, so the
    comparison is skipped and the caller falls back to an issue comment.
    """
    info = pr_details(repo, pr)
    if not info.is_open:
        return info
    if info.base != base:
        raise HeadMovedError(
            f"{repo}#{pr} base is {info.base!r}, but this review verified "
            f"{base!r}; refusing to publish against another base"
        )
    if info.head.lower() != head.lower():
        if allow_head_moved:
            logger.warning(
                "%s#%s head moved from %s to %s; publishing because "
                "--allow-head-moved was passed",
                repo,
                pr,
                head[:8],
                info.head[:8],
            )
        else:
            raise HeadMovedError(
                f"{repo}#{pr} head is {info.head[:8]}, but this review verified "
                f"{head[:8]}; re-read the new commits or pass --allow-head-moved "
                "explicitly"
            )
    return info


def current_login() -> str:
    login = _gh(["api", "user", "--jq", ".login"]).strip()
    if not login:
        raise GitHubError("gh did not report the authenticated login")
    return login


def read_thread_items(repo: str, pr: int) -> list[dict[str, str]]:
    """Review and issue-comment items, oldest first, with author and surface."""
    items: list[dict[str, str]] = []
    for path, surface in (
        (f"repos/{repo}/pulls/{pr}/reviews", "review"),
        (f"repos/{repo}/issues/{pr}/comments", "comment"),
    ):
        try:
            payload = json.loads(_gh(["api", path, "--paginate"]))
        except json.JSONDecodeError as exc:
            raise GitHubError(f"could not parse {path}: {exc}") from exc
        if not isinstance(payload, list):
            raise GitHubError(f"{path} did not return a list")
        for item in payload:
            if not isinstance(item, dict):
                continue
            user = item.get("user")
            author = str(user.get("login") or "") if isinstance(user, dict) else ""
            body = item.get("body")
            if not isinstance(body, str) or not body.strip():
                continue
            items.append(
                {
                    "surface": surface,
                    "author": author,
                    "created_at": str(
                        item.get("submitted_at") or item.get("created_at") or ""
                    ),
                    "state": str(item.get("state") or ""),
                    "body": body,
                }
            )
    items.sort(key=lambda item: item["created_at"])
    return items


def verify_published(
    repo: str,
    pr: int,
    *,
    round_number: int,
    head: str,
    flag: str,
    closed: bool,
    reviewer: str | None = None,
) -> dict[str, str]:
    """Read the thread back and confirm the review that landed is ours.

    The publish command exiting 0 only means GitHub accepted the request.
    An open PR that ends up with a conversation comment instead of a formal
    review breaks the merge gate without anyone noticing, and a body that
    lost its ledger breaks the next round. Both are checked here.
    """
    login = reviewer or current_login()
    expected_state = REVIEW_STATE[flag]
    matches: list[dict[str, str]] = []
    for item in read_thread_items(repo, pr):
        if item["author"] != login:
            continue
        try:
            ledger = extract(item["body"])
        except LedgerError:
            continue
        if ledger is None:
            continue
        if (ledger.round, ledger.head, ledger.flag) != (round_number, head, flag):
            continue
        if closed:
            surface_ok = item["surface"] == "comment"
        else:
            surface_ok = (
                item["surface"] == "review" and item["state"] == expected_state
            )
        if surface_ok:
            matches.append(item)
    if not matches:
        where = "issue comment" if closed else f"formal review ({expected_state})"
        raise GitHubError(
            f"published round {round_number} on {repo}#{pr}, but the thread has no "
            f"{where} by {login} carrying the expected ledger "
            f"(round={round_number}, head={head[:8]}, flag={flag})"
        )
    return matches[-1]


def followup_findings(findings: tuple[Finding, ...]) -> tuple[Finding, ...]:
    """Open medium/high findings that need a tracked follow-up after merge."""
    return tuple(
        finding
        for finding in findings
        if finding.is_open and finding.sev in ("high", "medium")
    )


def followup_block(
    findings: tuple[Finding, ...], *, repo: str, pr: int
) -> str | None:
    """The mandatory follow-up list printed after publishing on a closed PR."""
    pending = followup_findings(findings)
    if not pending:
        return None
    lines = [
        f"FOLLOW-UP REQUIRED on {repo}#{pr} (PR is closed/merged): "
        "create or link an issue for each open MED/HIGH finding before "
        "considering the review closed."
    ]
    for finding in pending:
        lines.append(
            f"- finding #{finding.id} [{finding.sev.upper()}] {finding.title}"
        )
    return "\n".join(lines)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish a review with the state ledger it needs."
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--flag", required=True, choices=FLAGS)
    parser.add_argument("--prose", required=True, type=Path, help="The review text")
    parser.add_argument(
        "--verdicts",
        type=Path,
        help="JSON with a findings list; omit for a review with no findings",
    )
    parser.add_argument("--head", required=True, help="Head SHA this review verified")
    parser.add_argument("--base", required=True, help="Base ref")
    parser.add_argument("--round", type=int, help="Override the derived round number")
    parser.add_argument(
        "--self-review",
        action="store_true",
        help="This session authored commits inside the reviewed head; the "
        "flag caps at comment and the ledger records it",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Compose and verify, but do not publish"
    )
    parser.add_argument(
        "--allow-head-moved",
        action="store_true",
        help="Publish even if the open PR head moved since --head (logged)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    try:
        # utf-8-sig reads plain UTF-8 and strips a leading BOM if some
        # editor added one. The prose is written by hand often enough that
        # a BOM is a realistic accident, and it would otherwise show up as
        # a JSON parse error or a stray character in the published review.
        prose = args.prose.read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        logger.error("could not read the prose: %s", exc)
        return 2

    if not prose:
        logger.error("the prose is empty")
        return 3
    if len(prose.encode("utf-8")) > PROSE_LIMIT:
        logger.error("the prose exceeds %d bytes", PROSE_LIMIT)
        return 3
    if MARKER in prose:
        logger.error(
            "the prose contains a %s block; the ledger is composed here, not "
            "written by hand",
            MARKER,
        )
        return 3

    findings: tuple = ()
    if args.verdicts is not None:
        try:
            payload = json.loads(args.verdicts.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("could not read the findings: %s", exc)
            return 2
        try:
            findings = parse_findings(
                payload.get("findings") if isinstance(payload, dict) else payload
            )
        except VerdictError as exc:
            logger.error("%s", exc)
            return 3

    try:
        check_flag(args.flag, findings)
    except VerdictError as exc:
        logger.error("%s", exc)
        return 3

    if args.self_review and args.flag != "comment":
        logger.error(
            "refusing --%s on a self-review: the reviewer authored commits "
            "inside the reviewed head, so the flag caps at comment",
            args.flag,
        )
        return 3

    round_number = args.round if args.round is not None else next_round(args.repo, args.pr)

    body = compose(
        prose,
        findings,
        head=args.head,
        base=args.base,
        round_number=round_number,
        flag=args.flag,
        self_review=args.self_review,
    )

    try:
        verify(body, head=args.head, flag=args.flag, self_review=args.self_review)
    except LedgerError as exc:
        logger.error("%s", exc)
        return 4

    if args.dry_run:
        print(body)
        return 0

    try:
        info = preflight(
            args.repo,
            args.pr,
            head=args.head,
            base=args.base,
            allow_head_moved=args.allow_head_moved,
        )
    except HeadMovedError as exc:
        logger.error("%s", exc)
        return 6
    except GitHubError as exc:
        logger.error("%s", exc)
        return 5

    closed = not info.is_open
    body_file: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(body)
            body_file = Path(handle.name)
        publish(args.repo, args.pr, args.flag, body_file, closed=closed)
    except (GitHubError, OSError) as exc:
        logger.error("%s", exc)
        return 5
    finally:
        if body_file is not None:
            body_file.unlink(missing_ok=True)

    try:
        verify_published(
            args.repo,
            args.pr,
            round_number=round_number,
            head=args.head,
            flag=args.flag,
            closed=closed,
        )
    except GitHubError as exc:
        logger.error("%s", exc)
        return 5

    print(f"published round {round_number} on {args.repo}#{args.pr} as {args.flag}")
    if closed:
        block = followup_block(findings, repo=args.repo, pr=args.pr)
        if block is not None:
            print(block)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
