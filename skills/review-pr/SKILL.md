---
name: review-pr
description: Review a GitHub pull request or branch diff with independent fresh-context reviewers, using the knowledge graph for structural context, verify the change against base and head, and publish the review with gh. Outputs a structured review with blast-radius analysis. Covers first-pass reviews and re-review rounds that verify prior findings against a new head, resumable in a fresh session with --resume via the review's state ledger.
argument-hint: "[PR URL, number, or branch name] [--resume] [--ci-gate]"
hooks:
  Stop:
    - hooks:
        - type: command
          command: python
          args: ["${CLAUDE_PROJECT_DIR}/scripts/pr_watch_hook.py"]
          timeout: 20
  SessionStart:
    - hooks:
        - type: command
          command: python
          args: ["${CLAUDE_PROJECT_DIR}/scripts/pr_watch_hook.py"]
          timeout: 20
  UserPromptSubmit:
    - hooks:
        - type: command
          command: python
          args: ["${CLAUDE_PROJECT_DIR}/scripts/pr_watch_hook.py"]
          timeout: 20
---

# Review PR

Review a pull request or branch against its base: the graph picks what to
read, the base ref proves what the diff actually changed.

Paths like `scripts/pr_ledger.py` and `scripts/publish_review.py` are
relative to the gryphon checkout. From a session in another repository,
call them by their absolute path there: the scripts are not copied into
the reviewed repo.

## Independence: the elephant and the goldfish

A review pass has two roles, and mixing them is how a review ends up
agreeing with itself.

- **The elephant** is this session. It owns the PR thread and the ledger,
  resolves base and head, collects graph facts and test results, verifies
  claims and publishes. It does not decide what is wrong with the diff.
- **The goldfish** are fresh subagents. Each one gets the review packet and
  one lens. It never sees the conversation that produced the packet, the
  orchestrator's hypotheses, or another lane's findings.
- **The verifier** is another fresh subagent. It gets the merged findings,
  not the lanes' reasoning, and its job is to falsify each one in the source.

The split is the Elephant-Goldfish model: a context-rich session prepares
the material; stateless reviewers examine it without the context that
produced it (Google, `github.com/google/elephant-goldfish-model`). A
reviewer that has already read a proposed finding looks for confirmation; a
reviewer that has read the author's explanation grades the explanation.
Neither is the review the author needs. Model choice is not part of the
split: a lane can run on the same model, a smaller one, or a different one.
The fresh context and the packet are what keep it independent. Use the
strongest model for the verifier and for correctness on a high-risk path,
and a cheaper one for a mechanical lens. Not every review needs lanes — a
small, low-risk diff can stay on the `review-delta` quick look — but a merge
gate that ran no lane is `single-context` and says so.

### The review packet

Write one packet per pass — two on a resumed round — outside the
repository, and give every lane its path. The packet is facts, never
conclusions:

- repository path, PR number and URL, base ref and **full base SHA**, head
  ref and **full head SHA**;
- the PR title and body, and the issue it closes, verbatim — the author's
  statement of intent is evidence, not a verdict;
- changed files, additions/deletions, commit count, and the command that
  prints the diff (`gh pr diff <n>` or `git diff <base>...<head>`);
- graph facts: risk score, changed functions, callers outside the diff, test
  gaps, affected flows, and the graph's build branch/SHA;
- deterministic results: `check_undefined.py` (clean / N introduced /
  not checked), and the blast-radius tests run locally with their
  pass/fail/not-run status. CI status enters the packet only under
  `--ci-gate` — without the flag it is not collected at all (see
  *CI posture*);
- which high-risk paths the diff touches (the list under *Paths that earn a
  deep read*);
- a resumed round writes two packets: the **carried packet** (open finding
  id, title, files, severity) for the verifier, and the **delta packet**
  (the delta diff and its files) for the discovery lane. Never the previous
  review prose, the author's replies, or the last round's verdict.

Do not put a suspected bug, a severity, a "smells like", or a suggested fix
in the packet. If the packet contains the answer, every lane will find it.

### Lanes

Run these in parallel, each in a fresh subagent context. Give each one the
packet path and its own brief; do not paste the other briefs.

| Lane | It looks for | It must not report |
|---|---|---|
| **Correctness** | behavior that is wrong at head, regressions, broken call paths, unhandled states, races, swallowed errors | style, naming, missing tests |
| **Tests and contracts** | a test gap that lets a real regression through, tautological or mocked tests, public signature/return/exception/field changes whose callers or tests were not updated | correctness bugs outside that lens |
| **Blast radius** | callers outside the diff, inheritance and dynamic dispatch, auth/permissions, billing/totals, migrations/backfills, CI credentials, defaults, installers/updaters, concurrency and retries | nits and hypotheticals with no call path |
| **Intent** (only when the body or linked issue states acceptance criteria) | a stated behavior the diff does not deliver, scope the PR did not declare | product taste or scope you would have chosen |

Default is three lanes: correctness, tests and blast radius. Use two
(correctness and tests) only on a small, low-risk diff; the blast-radius
lane is mandatory when the diff matches *Paths that earn a deep read*. The
intent lane is for a PR that makes a promise; do not invent one. The model
behind a lane is a cost choice; it does not have to match this session's
model. If the harness gives every lane the orchestrator's model, say
`single-model` in chat and in the review notes: the lanes are still
independent - the fresh context is what makes them so - but the reader
should know the model split was not available.

The packet is where a lane starts, not the boundary of what it may read.
A lane reads outside the diff to confirm a call path, a caller or a test.
It does not re-run a test or re-grep a graph fact the packet already
records unless a finding depends on it: re-deriving the same fact is not a
second opinion. Every claim it reports is verified in the source at head;
one it cannot verify comes back `unverified`, not as a finding.

Each lane returns one finding per **class** of bug, with:

- `file:line` at head, and the base path when the claim is "this already
  happened before the branch";
- severity `high`, `medium` or `low` — the ledger's scale, not a new one;
- the claim in one sentence, the call path or test that shows it, and what
  would prove it false;
- `confidence` (`high`, `medium`, `low`) and the exact commands or reads
  used.

A lane is not a vote. Two lanes agreeing raises confidence; it does not
prove the finding. A lane that cannot verify a claim says so and returns it
as `unverified`, not as a finding.

### Failures and fallback

- A lane that times out, fails, or returns no report did **not** review.
  Retry that lane once. If it fails again, record it as **not run** in chat
  and in the review notes. Never count it as a lane with zero findings, and
  never re-dispatch the whole set because one lane failed: the lanes that
  returned are evidence, and a second wave re-does their work.
- If no lane can run, stop: an approval from a pass that never happened is
  the one failure that looks like success.
- If the harness cannot spawn subagents, the pass can still run in one
  context, but it is not an independent review. Say `single-context` in
  chat, keep the packet/lane split in the transcript so the reader can see
  what was not separated, and do not claim the review had independent eyes.
  The same applies to a resumed round: verify carried findings in a fresh
  session when one is available.

## Yak-shaving budget

The pass pays for evidence, not for plumbing. Environment setup is a means
with a documented recipe; a review that spends its session making the
environment work is a stalled review, not a careful one.

- **Setup runs once, up front, in order:** worktree → env files →
  `review_env.py prepare` → dedicated test database → tests. Discovering a
  missing `.env` from a failed pytest run means the recipe was skipped,
  not that it failed.
- **One diagnosed retry.** A command that failed for environment reasons
  gets one fix and one retry. The second failure is recorded as
  `not run: <cause>` in the packet and the pass continues. Three attempts
  at the same plumbing is not persistence; it is the review stalling.
- **Never re-derive a fact already collected.** The packet, the ledger and
  the thread are the record. If context was compacted or a fact is lost,
  read the artifact back instead of re-running the graph call, the `gh`
  fetch or the diff that produced it: a repeated call on an unchanged head
  returns the same result at full price.
- **Do not install what a reuse path provides.** `review_env.py` exists
  because a fresh `npm ci`/`poetry install` per worktree was the slowest
  part of the review. Exits 2 and 4 mean "say what you will do instead",
  not "install anyway".
- **Fixing findings is a different job.** A review that ends in fix
  commits turned the reviewer into the author mid-pass. If the same
  session does it anyway, what follows is the reviewer verifying their own
  code — `self_review` in the ledger is then mandatory, not optional (see
  *State ledger*).

## CI posture

CI is advisory by default — and silent. Without the flag the pass never
waits for checks, never treats a check as the merge gate, and says nothing
about CI: not in the review body, not in a follow-up issue, not even to
note that it did not run or that failures should be ignored. A cancelled,
queued or timed-out job is not evidence of anything. The evidence for this
pass is the local blast-radius tests and the lanes.

`--ci-gate` is the opt-in, passed by the person asking for the review.
With it, completed failing checks count as blocking input to the flag the
way an introduced correctness finding would — and then, and only then, CI
may be collected and cited in the body. The pass may wait for checks still
running — a bounded wait: poll a few times over minutes, then record the
checks as `pending` rather than blocking the round. A check that cannot
produce a verdict (queued, cancelled, out of budget) cannot produce a gate
either, flag or no flag.

This holds in unattended rounds too: the watcher never consults CI, so
there is nothing to opt into there.

## State ledger

Every published review carries a machine-readable footer. It is the reason
re-review can be resumed: the thread is the state, so a fresh agent session
continues a round with no local file and no memory of the last one.

```html
<!-- gryphon-review-state {"v":1,"head":"964e6756f0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5","base":"staging","round":3,"flag":"request-changes","findings":[{"id":3,"status":"open","sev":"high","title":"Retry path skips the backoff","files":["src/net/retry.ts"],"origin":"introduced"}]} -->
```

Build it with `scripts/pr_ledger.py` — never hand-write the JSON. That module
owns the escaping, the schema check, the resume decision and the delta
filter, all covered by `tests/test_pr_ledger.py`. Re-deriving them in prose
is how a `-->` in a finding title silently truncates the ledger.

```python
from pr_ledger import Finding, Ledger, decide, render, touches_open_findings

ledger = Ledger(
    head="<full 40-char sha>", base="staging", round=1, flag="comment",
    findings=(
        Finding(id=1, status="open", sev="high",
                title="Retry path skips the backoff",
                files=("src/net/retry.ts",)),
    ),
)
body = prose + "\n" + render(ledger) + "\n"
decision, reason = decide(ledger, current_head=sha, current_base="staging")
```

- One line, last thing in the review body. `head` is the full 40-char SHA the
  pass verified, `base` the base ref at that time, `round` 1-based, `flag`
  what was published (`comment`, `request-changes` or `approve`).
- `findings[].id` is stable for the whole PR. A finding opened as `#3` is
  still `#3` in round 9 after being resolved. New findings continue at
  `max(id) + 1` (`ledger.next_id()`); never renumber, never reuse an id.
- `status` is `open`, `resolved` or `obsolete`. Terminal states stay in the
  array — that is what stops a later round from re-reporting settled work.
  See *Ledger growth* for why compaction may not drop ids.
- `sev` is `high`, `medium` or `low`. `title` is one line. `files` lists what
  the finding touches, which is what makes the delta filter cheap.
- `origin` is `introduced` or `pre_existing`. A find that predates the branch
  is `pre_existing`: it never gates the merge, however high the severity, and
  it leaves the PR as a follow-up issue. The field is optional on read and
  defaults to `introduced`, which is the safe direction — an unlabelled
  finding can still block. Do not label it from the shape of the diff: prove
  it with `git show origin/<base>:<path>` before writing the field.
- A `pre_existing` finding that is spun out to an issue moves to `obsolete`,
  not `open`. The watcher already ignores it when deciding whether a PR is
  owed a round; leaving it `open` would claim the PR still has work it does
  not.
- `self_review` (optional, v1) — `true` when the reviewing session authored
  commits inside the reviewed head: fix-ups between rounds or a branch it
  wrote end-to-end. `git log <base>..<head> --format=%an` shows it. Absent
  parses as `false`. A self-review caps the flag at `comment`: requesting
  changes on your own commits is theatre, and approving them proves
  nothing.
- The footer is a **snapshot of the review that wrote it**, not the live
  state of the PR. An author can replace `Closes #1373` with `Refs #1373`
  after the review and resolve the finding before merging; the old footer
  still says `open`. Never edit a published footer by hand — the next round
  (or the follow-up issue) is the source of truth for what was resolved.
- `render()` escapes `<`, `>` and `&` inside the JSON strings as
  backslash-u plus the 4-hex codepoint (U+003C, U+003E, U+0026). The block
  lives in an HTML comment, so a literal `-->` in a finding title would
  close it early. `parse_block` raises `LedgerError` on a block it cannot
  read; never degrade that to "no ledger", because that means round 1 and
  re-reports everything a previous round settled.
- `extract()` reads the **last** block in a body. The ledger is the last
  thing in a review, but a resuming agent can quote the previous body in
  its prose, so a stale copy may sit ahead of the current one. Never write
  a ledger into the prose yourself; `round_artifact.py` rejects it.
- Inspect an existing body without writing a round:
  `python scripts/pr_ledger.py <body-file> --current-head <sha> --current-base <ref>`.

## Ledger growth

The array grows for the life of the PR and is never pruned. Real PRs land
around 10–15 findings, so this is fine until it is not, and the failure
mode should be fixed deliberately rather than mid-round.

Compaction must preserve **identity**, not just content: dropping a resolved
finding lets a later round re-raise it as new, and the author sees a fix they
already shipped rejected twice. Fold terminal runs into one anchor entry
that keeps the id reserved rather than dropping ids. `v` exists for this —
`decide` refuses an unknown version rather than guessing, so a format change
has somewhere safe to land.

## 1. Resolve the change set

- **GitHub PR** (URL or number):
  `gh pr view <n> --repo <owner>/<repo> --json title,body,author,baseRefName,headRefName,files,additions,deletions,state,commits`.
  The `files[].path` list is the authoritative change set — pass it to every
  graph call below as `changed_files`. Note `baseRefName` (the base) and
  `headRefName`. `state` (`OPEN`/`MERGED`/`CLOSED`) is the first gate, not
  an afterthought: it goes to `decide(...)` as `pr_state`, and a merged or
  closed PR ends the pass before any other work — there is no merge left
  to protect.
- **Local branch**: `git diff --name-only <base>...<branch>` and use `<base>`
  as `base` in graph calls.
- Never rely on graph auto-detect for a remote PR: it diffs the working
  tree, which may sit on an unrelated commit.
- **PR already reviewed?** The change set is the delta since the last
  reviewed head, not the full file list. Read *State ledger* and
  *Re-review* before any graph call.

Building the packet is the last thing this session does before it stops
reading for findings. Resolving the change set is fact collection; forming
an opinion here is exactly the contamination the lanes exist to avoid.

## Re-review: continuing a reviewed PR

When the PR already has review rounds (yours or others'), the unit of
work is the **open findings list**, not the full diff.

`review-pr <pr> --resume` runs this pass. It is stateless by design: the
ledger in the thread is the only thing carried between rounds, so the same
command works in a fresh session with no memory of the previous one.

1. **Pull the whole thread** — three different surfaces:
   - `gh api repos/<o>/<r>/pulls/<n>/reviews` → formal reviews (`state`,
     `body`, `submitted_at`)
   - `gh api repos/<o>/<r>/issues/<n>/comments` → conversation replies
     (the author's "fixed it" claims live here)
   - `gh api repos/<o>/<r>/pulls/<n>/comments` → inline review comments

   Walk the reviews newest-first. The ledger lands in either the first or
   the second surface — `gh pr review` submits a formal review, `gh pr
   comment` an issue comment — so merge both and take the newest block
   (`pr_ledger.latest`). Then `decide(...)` settles what this pass is;
   it returns the decision and a one-line reason, so report both:

   - **first-pass** → no ledger in the thread. Full pass, no resume
     shortcut, and say the ledger starts now. An edited-away block reads
     the same as a PR reviewed before ledgers existed.
   - **newer-schema** → an unknown `v`. Stop; the block is from a newer
     gryphon.
   - **retargeted** → `base` moved, which invalidates every finding.
     Full pass, new ledger, say why.
   - **already-reviewed** → `head` equals the ledger's. Report it and
     stop; never post a second review for a head already covered.
   - **rounds-exhausted** → the caller's `max_rounds` cap (3 by default).
     Stop here, and make the last message count: ask the author to step back
     and reconsider the approach instead of opening another round of line
     fixes. Two agents trading fixes can keep a PR alive indefinitely, and
     past the third round most of what a reviewer finds was already on the
     base.
   - **merged** → `pr_state` says the PR already merged. Stop: a pass now
     is a post-merge note, `comment`-flagged at most, and findings that
     were still open belong to a follow-up issue — there is no head left
     to gate.
   - **closed** → the PR was closed unmerged. Stop.
   - **resume** → round `round + 1`. The open list is the array, the
     delta is `ledger.head..<current head>`.

   Author replies claiming a fix are claims, not evidence.

   Run the read through the script, not by hand:

   ```bash
   python scripts/pr_comments.py --repo <o>/<r> --pr <n> --since last-round
   ```

   It merges the three surfaces, drops bots and ledger bodies, flags the PR
   author, and cuts at the newest round in the thread. Put each reply in
   chat before the verdict — the author wrote it expecting an answer, and
   the diff never shows that they did.
2. **Isolate the delta.** `git fetch origin <head>` + `git diff
   <ledger.head>..origin/<head>`. Without a block, fall back to the head
   SHA cited in the body, then to bounding by `submitted_at` against the
   commit list. Review that delta plus only the files in
   `ledger.open_files`. Merge commits inside the delta carry base-branch
   commits — they belong to the base, not to this review. Before any
   graph call, run `touches_open_findings(ledger, <delta files>)`: if it
   is False, no open finding can be resolved or regressed, so say the
   delta is irrelevant and stop before spending a pass on it.
3. **Verify each open finding at head.** Read the cited symbol at head.
   Resolved means: the fix matches one of the suggested resolutions
   *and* a regression test covers the behavior. A test that mocks the
   function under test proves nothing — check what it asserts. Also
   re-check "dead code" and "nobody calls this" claims from previous
   rounds: the fix may have revived the call path. A carried finding that
   turns out to predate the branch is relabelled `pre_existing`, never
   silently dropped: same id, and it stops gating the merge even while
   open. Write the verdict
   against the carried id — `#3` stays `#3` — and move it to
   `resolved`, `obsolete` or leave it `open`.

   Run this verification in a fresh verifier subagent when one is available.
   Give it the carried finding (id, title, files, severity) and the head
   checkout — not the previous review prose, the author's replies, or the
   last round's verdict. Its job is to prove each carried finding resolved
   or still open, not to re-review the PR. If no subagent tool is available,
   mark the round `single-context` and verify in a fresh session when one is.
4. **Re-run what was red first.** Tests that failed in previous rounds
   are the cheapest oracle — run them before the broader suite. Run
   `scripts/check_undefined.py` on the delta files too (section 3): a fix
   commit that restores a call path often drops the import with it, so a
   round that verifies only the intended fix can carry the new breakage
   forward as resolved.
5. **Expect breakage inside the fix.** Fix commits often introduce new
   issues (a re-added call path drops an import, a restored fan-out
   drops the debounce). Run a separate delta lane for this when one is
   available: it gets only the delta and the correctness brief, never the
   carried findings, so it reviews the change instead of grading the fix.
   Diff the delta fresh either way; don't assume a fix commit is only a fix.
6. **Body continuity.** Title the pass ("segunda passada", "quarta
   passada"), open with per-item resolution status keyed to the prior
   numbering, then new findings. Never re-report a resolved item as
   new; never re-list nits already raised unless they regressed. Carry
   every prior finding forward with its verdict and append the new ones
   to the same array — the ledger is the record, so a dropped id is a
   finding the next round will raise again.

## Responding to the author's replies

A reply is part of the review. Read it, check it, answer it — in the
thread, where the author will look first.

The replies belong to the elephant, not to the discovery lane. A reply can
be handed to the verifier as a claim to check, never as evidence.

- **A claim is checked against head, not against its own confidence.**
  "Os dois bloqueios foram corrigidos" is one check per finding, with the
  file and line at head; "fiz merge da main para gerar a migrate" is a
  `git log`/`git ls-tree` on the branch, not a sentence. What step 3
  verified is the verdict; what the author wrote is the input.
- **React on the comment itself.** `pr_comments.py --react <emoji>`:

  | Reaction | When |
  |---|---|
  | `eyes` | the reply is read and being verified |
  | `+1` | every claim in it holds at head |
  | `confused` | a claim does not hold; the reply text says which finding |

  `+1`, never `hooray`/`rocket`: a review acknowledgement is not
  applause. Never react to your own review body, to a bot, or to the
  ledger comment — the script already skips those. A reaction is not a
  verdict: it never changes the flag, and `confused` is only honest next
  to the evidence that contradicts the claim.
- **Answer the ones that need it.** A reply that contests a finding, or
  that fixes something other than what was asked, gets a threaded answer:
  `--reply-id <id> --reply-text "..."`. Inline comments get a real thread
  reply; a conversation comment is quoted and mentioned. Cite the finding
  id and the evidence (`src/x.ts:42`, the test that covers it). Draft it
  in chat and post only after an explicit yes, same as the review body.
- **The published round opens with the replies it read.** One line per
  reply — "`#3` corrigido em `src/x.ts:42`, coberto por
  `test_retry.py`" / "`#4` não se sustenta: o caminho ainda engole o
  erro" — then the new findings. Not "o autor disse que corrigiu": what
  you verified, and where.
- **Unattended rounds react only after verification.** `+1` or
  `confused`, never `eyes` (which claims a human is on it), and no prose
  replies: the runner has no one to approve the wording.

## Unattended rounds

When no human is in the loop (the watcher, or the CI re-review job), the
agent proposes the flag and this policy decides what it may publish:

| Situation | Flag |
|---|---|
| A `high` finding an earlier round raised is **still open** at the new head | `request-changes` |
| A `high` finding is `pre_existing`, however severe | `comment` — it never gates the merge |
| A `high` finding this round raised for the first time | `comment` |
| A `low` or `medium` finding is open | `comment` |
| Nothing open, no new findings | publish nothing — no-op round |
| Merge recommendation positive | **never** `approve` |

The first row is a disconfirmation, not a disagreement: a blocker was
already raised, the author pushed, and it is verifiably still there. A
human reviewer blocks on that without re-deriving the analysis. It also
needs the verifier: if the verifier did not run, a carried high finding is
not verified, so publish `comment` and say what was not verified instead of
blocking the merge on an unchecked claim. The
second row is the bot's first disagreement with new code — an opinion, and
a merge blocked on an opinion costs more than one missed.

Deciding this requires the verdict be written against the **carried id**,
never re-derived from a fresh read of the diff. `pre_existing` is the one
label that overrides severity: `escalate()` skips it, because holding a
merge over a bug the branch inherited punishes the wrong person. The
interactive path is guarded too: `publish_review.py` refuses
`--request-changes` when no open finding was introduced by the diff.

The agent proposes a flag; the policy has the last word.
`pr_watch.escalate(previous_ledger, verdicts)` computes the allowed flag
and `round_artifact.resolve_flag(...)` is what the CI job calls. It derives
"was this finding already raised?" from the previous ledger's open ids
rather than from a field in the verdict — a field the model can forget to
set would downgrade every escalation to a comment, which is a failure that
looks like the system working. With no previous ledger the round can only
comment, and that is the safe direction.

Never escalate on `low`: nits and test gaps belong in follow-up issues,
not in a merge block. And never auto-approve — an unattended approve can
merge a PR nobody read. In interactive use nothing changes: the flag is
proposed in chat and published only after an explicit yes.

`pr_watch.render_round_body(ledger, verdicts, prose)` builds the body so a
round can never be published without the ledger the next round needs.

## Watching a PR

Publishing a review with `--request-changes` is the trigger. It means the
author now owes a correction, and that fact is already durable in two
places any later poll can read: the search index answers
`repo:<owner>/<name> reviewed-by:<you> is:pr is:open`, and the ledger in the
thread knows which findings are still open. So a watcher finds its own scope
by asking — **there is nothing to register and no label to apply**, which
means there is no step that can be forgotten.

A PR qualifies for a round when all three hold: you reviewed it, its ledger
still carries an open finding, and the head moved since that ledger was
written. When the round clears the last finding, the PR drops out on its
own.

Two ways to drive it, same scanner underneath.

**In the session you already have open** — the default, and what the
review-pr skill wires up for itself. `pr_watch_hook.py` runs at three
points and hands the pending round back to the agent:

| Event | Catches |
|---|---|
| `Stop` | the author pushed while you were reading; the round continues with no typing |
| `SessionStart` | you came back to the terminal and something landed while you were gone |
| `UserPromptSubmit` | you asked something and a push is waiting |

All three accept `additionalContext`, which is the only channel they share.
It is the non-error one: the transcript labels it "Stop hook feedback", not
a hook error. `UserPromptSubmit` is the delicate one — it blocks model
processing until the hook returns, and a hook that times out there has its
context *discarded*, so the poll is throttled and shared across all three
events. One poll per interval, whichever event arrived first.

Nothing runs while you are away and nothing posts under your name while you
sleep. The round happens where you can watch it, interrupt it, or redirect
it. What it removes is the remembering.

**Headless**, for when you want it to run without the session:
`review_watch.py` polls and invokes the agent itself. Same `survey()`, same
escalation check, plus a lock so two polls cannot post two reviews for one
head. Opt in deliberately:

```bash
python scripts/review_watch.py --repo <owner>/<name> --dry-run
python scripts/review_watch.py --register --repo <owner>/<name> --interval-minutes 15
python scripts/review_watch.py --unregister
```

**In CI**, for PRs where nobody has a session open: `pr_rereview.yml`
resumes on `synchronize` and `round_artifact.py` composes the body for the
privileged job to post.

`pr_watch.py` is the scanner both the hook and the runner call, so the
decision is free and identical wherever it is made:

```bash
python scripts/pr_watch.py --repo <owner>/<name> --json --max-rounds 3
python scripts/pr_watch.py --repo <owner>/<name> --check   # exit 1 when ready
```

Exit codes: `0` nothing to do, `1` at least one PR is ready, `2` the
repository could not be queried, `3` a thread carried an unreadable ledger.

Pass `--label <name>` to narrow the scan, which is how one PR gets paused
while the rest keep running. The default is every PR you reviewed.

The watcher follows the work, not a configuration. It reads the `/cwd`
Claude Code reports in the hook input — the worktree root after the agent
enters a worktree, the new directory after a `/cd` — and takes the
repository from that checkout's `origin`. A session in the cvld checkout
watches cvld; one in the gryphon checkout watches gryphon. Nothing to set
per repo, and it stays right when you move between them.

`GRYPHON_PR_WATCH_REPO` overrides with a comma-separated list, for the case
where a repo is reviewed without being checked out:

```
GRYPHON_PR_WATCH_REPO=Ativos-Tecnologia/cvld,jjgouveia/gryphon-standalone
```

A session outside any checkout, with no override, watches nothing — which
is the honest answer rather than a guess. One repo failing does not disable
the others, but a poll where *every* repo fails is reported rather than
answered with "nothing to do": a mistyped list must not look like a quiet
afternoon.

`GRYPHON_PR_WATCH_INTERVAL` (seconds, default 45) throttles the poll. It
is shared across the three events, so three turns inside a minute cost one
poll, not three.

Running locally is strictly better than in CI for the code itself: it has
the checkout, the virtualenv and the graph, so it can run the affected tests
from step 4, and its reviews are attributed to you rather than to
`github-actions[bot]`.

What the headless runner guards:

- **One round at a time.** Task Scheduler will start a second instance
  while the first runs, and two agents on one PR post two reviews for one
  head. A lock file keyed on the pid prevents it, and a lock left by a
  killed process is reclaimed — a lock that wedges looks exactly like
  "nothing to review" forever.
- **The published flag is checked afterwards.** The runner reads the thread
  back and compares against `pr_watch.escalate`. An agent that published
  `request-changes` without a carried blocker is reported as a policy
  violation rather than left blocking a merge quietly.
- **A head that moved mid-round** is noted, not treated as failure; the
  ledger records what was reviewed and the next poll takes the new head.

The CI round needs `pull-requests: read` on the analysis job: `contents:
read` grants no such scope, so the ledger lookup would come back empty and
every PR would look like round 1.

## Auditing the trail

The watcher only continues PRs that already carry a ledger. It cannot see a
review that was posted without one, a PR whose review was requested and
missed, or a merged PR whose open `medium`/`high` finding never became an
issue. `scripts/audit_reviews.py` checks that trail across repositories:

```bash
python scripts/audit_reviews.py \
  --repo Ativos-Labs/api-celer,Ativos-Labs/front-celer,Ativos-Labs/julia-back-end \
  --since 2026-11-24T00:00:00Z
```

It reports:

- formal reviews without a readable `gryphon-review-state` footer;
- footer head vs. the commit GitHub attached the review to;
- round numbers with holes (1, 3, 4);
- open non-draft PRs with `review_requested` for the reviewer and no review
  or ledger (the catch-up the event may have missed: also run
  `gh search prs --repo <owner>/<repo> --review-requested <you> --state open`
  in the sweep);
- merged/closed PRs whose newest ledger has open `medium`/`high` findings
  and whose cross-referenced issues/PRs do not cite them (by finding id such
  as `achado 2`, or by title overlap).

Exit codes: `0` clean, `1` gaps found, `2` a repository could not be queried,
`3` bad input. Run it after a sweep or as a scheduled job; `--json` emits the
raw result and `--from-json` replays a saved/offline fixture. Its follow-up
check is a heuristic for a human to confirm, not a merge gate by itself.

## Paths that earn a deep read

The ~5-call budget in step 2 is a default, not a ceiling. A diff that
touches any of these gets the full pass however small it looks: the
blast-radius lane reads the callers, opens the base and runs the domain
tests, and the pass never approves on the diff alone.

- auth, permissions and anything that answers "who can see this"
- billing, invoicing and anything that computes a total
- migrations, schema changes and data backfills
- CI workflows, release scripts and anything holding repo credentials
- settings that change a default for everyone (`DEBUG`, timeouts, flags)
- installers, updaters and code that runs on someone else's machine

A small diff with a big blast radius is the shape that gets waved through.
When a path matches, say in the review that you read it deeply and what you
checked, so the author can tell a deep pass from a shallow one.

## 2. Graph pass

1. `get_minimal_context_tool(task="review PR #<n>", changed_files=<list>)`.
   - On `status: not_ready` with `reason: stale_graph`:
     - Check `built_on_branch`/`built_at_sha`.
     - If the graph was built on the **PR base branch** or an ancestor of
       it, it is usable — continue with explicit `changed_files`.
     - If the graph was built on a **different branch** (e.g. `new-main`
       while reviewing a PR against `staging`), first check whether the
       changed files and their callers are already in the graph. A PR against
       `main` reviewed from a feature checkout usually is. Rebuild only when
       the graph is missing those files or was built from an unrelated
       history. A worktree is for running the PR's tests; it does not need
       its own graph unless this check says otherwise.
     - A rebuild runs **in the shell, never through
       `build_or_update_graph_tool`**: a full build inside the MCP server
       blocks every other graph call for minutes. Use a worktree **outside**
       the repository (or the parent checkout only when it is clean):
       ```bash
       git worktree add ../.wt-pr<n>-base origin/<PR_base_branch>
       gryphon build --repo ../.wt-pr<n>-base
       ```
       Never create the worktree at `.wt-pr<n>` inside the checkout. Keep it
       outside: the graph watcher follows the whole tree, and a copy that is
       not a registered worktree (or an older gryphon) would be indexed into
       the parent graph. Pass `repo_root` explicitly to all graph calls, and
       remove the graph worktree when the review is done:
       ```bash
       git worktree remove --force ../.wt-pr<n>-base
       ```
     - If the build commit is gone from the clone (history rewrite / shallow
       fetch), a diff-based update cannot run: do a full CLI build with
       `gryphon build --repo <path> --skip-postprocess`. Do not use the MCP
       build tool for a full build.
   - On `status: ok` but `_graph.built_on_branch` differs from the PR base,
     warn in chat but continue: the graph is usable for structural queries
     but `detect_changes` risk scores may be off.
2. `detect_changes_tool(changed_files=<list>, detail_level="minimal")` →
   risk score, test gaps, affected flows. If the graph was just rebuilt,
   the risk scores now reflect the correct domain.
3. For each high-risk function:
   `query_graph_tool(pattern="callers_of", target="<fn>")` finds call sites
   the diff does not show (inheritance, dynamic calls, signals), and
   `pattern="tests_for"` confirms whether a reported test gap is real.
   Flag public-API changes whose callers were not updated.
4. Escalate to `get_review_context_tool(detail_level="minimal")` or
   `get_impact_radius_tool` only when a high-risk item stays unclear.
   Budget: ~5 graph calls per review (excluding the rebuild).

The packet records which of these calls ran and the head they described.
On a resumed pass — or after losing in-context state — read the packet
back instead of re-running them: a graph call on an unchanged head returns
the same result at full price.

Put the result in the packet. A risk score is not a finding: the
correctness or blast-radius lane turns it into one.

## 3. Verify against base and head

These are facts for the packet. Run them before dispatching the lanes; a
lane that has to re-derive the diff is slower, not more independent.

- `gh pr diff <n>` is the real diff; cross-check the file count against
  step 1.
- Read the pre-change state on the base ref:
  `git show origin/<base>:<path>` or
  `gh api repos/<owner>/<repo>/contents/<path>?ref=<base>`. Never claim
  "already did X" or "nobody called Y" without base evidence.
- Judge the diff against the PR description and code, not against the
  author's narrative alone.
- Without `--ci-gate`, `gh pr checks` is not fetched and CI never appears
  in the body or a follow-up issue — the local blast-radius tests are the
  evidence for this pass. With the flag, only checks that produced a
  verdict may be cited. See *CI posture*.
- Large remote PRs: review in a worktree outside the repository
  (`git fetch origin <head>` +
  `git worktree add ../.wt-pr<n> origin/<head>`), not in a dirty workspace
  and never inside the checkout; keeping it outside avoids the parent graph
  watcher entirely. Prepare dependencies with `scripts/review_env.py` (see
  *Dependency reuse*) instead of installing them per worktree. Remove the
  worktree when the review is done:
  `git worktree remove --force ../.wt-pr<n>`.

### Undefined names: the check a diff cannot do

A diff can break a file without touching the line that breaks. The case this
section exists for: a commit deletes `from itertools import chain` in the
same hunk that deletes the one caller it noticed, and two
`chain.from_iterable(...)` calls survive outside every hunk. `gh pr diff`
tells a coherent story, the module still imports, and the failure only shows
up when that branch runs. No amount of reading the diff finds it.

Run the checker on the files step 1 listed, before trusting the diff:

```bash
python <gryphon>/scripts/check_undefined.py --repo . --base origin/<base> \
  --files <path> [<path> ...]
```

It lints the touched files with `ruff --select F821,F811` and classifies each
hit against the same file at `<base>`:

- `introduced` — the name resolved at base and does not at head;
- `pre_existing` — already broken at base, so it is the base's debt;
- `unknown` — no base version to compare against.

Exit `1` means something was introduced, `2` that no checker could run.

- An `introduced` hit is a `high` finding: it is a guaranteed `NameError` on
  that path, not a style opinion. Cite `file:line` and the symbol. The
  verifier still confirms the line at head before this gates a merge.
- Group by class, as the Output section says: two surviving
  `chain.from_iterable` calls in one file are one finding with two sites.
- `pre_existing` never gates the merge. Mention it as a follow-up at most,
  and never relabel it `introduced` to make it block.
- Exit `2` is *not checked*, not *clean*: say so in chat, the same way you
  report a test suite you could not run.
- Non-Python files come back as skipped. Do not claim they were checked.
- Report the result in chat next to the graph metrics — clean, N introduced,
  or not checked — so the reader can tell the check ran.

## 4. Tests (when the environment allows)

Tests are facts for the packet; the tests lane reads them. Run them before
dispatch, or record that they were not run so no lane implies they passed.

Scope is the blast radius, not the whole suite. Run the tests that reach the
changed symbols (`pattern="tests_for"`) and the changed domain's tests, then
stop. Do not run the full suite and do not wait for CI; if a relevant test
cannot run locally, record it as not run.

### Dependency reuse

A fresh worktree has no virtualenv and no `node_modules`, and installing them
is the slow part of running the review. Do not install in the worktree before
asking the helper whether it already has an environment for these inputs:

```bash
python <gryphon>/scripts/review_env.py prepare --repo ../.wt-pr<n> \
  --base origin/<base>
```

It hashes the lockfile, manifest, runtime and OS/arch, then:

- dependency key matches and the parent environment is safe to share → links
  `node_modules` to it and prints the existing Poetry interpreter; nothing is
  installed. If the parent Poetry environment has the project itself installed
  (package mode), the helper uses a cache environment instead, so tests import
  the worktree's source rather than the parent checkout;
- dependency key differs → builds **one** environment per key in the cache and
  reuses it from every worktree at that state;
- a real `node_modules` already exists → leaves it alone, or exits `3` when it
  cannot prove the tree matches the lock; `--force` moves it aside (renamed,
  never deleted) and links the cached tree.

**Tell the user what happened.** After `prepare`, say in chat whether the
environment was reused or built, before running the tests. The action line is
the source of truth:

- `reused-base`, `reused-cache`, `reused-link`, `kept-existing` -> nothing was
  installed; say what was reused and the short lock key;
- `linked-main` -> the parent `node_modules` was reused; no install;
- `linked-cache` with an `installing` line -> one cache env was built for this
  lock state; without that line, an existing cache was reused;
- `created-cache`, `installed-in-place`, `replaced-real`, or `synced-base`
  (`--fast`) -> say what was installed. For `--fast`, also say that the parent
  environment was mutated and needs `review_env.py restore`;
- exit `2` or `4` -> say the environment was not prepared and what you will do
  instead.

A silent shell command leaves the user guessing whether the review reused or
reinstalled dependencies; one sentence removes that ambiguity.

Use the interpreter it prints for the tests:

```bash
<venv>\Scripts\python.exe -m pytest ...   # Windows
<venv>/bin/python -m pytest ...           # POSIX
```

On Windows, run that command from `cmd.exe` or PowerShell, not Git Bash. Git
Bash prepends `C:\Program Files\Git\usr\bin` to `PATH`, and the MSYS2 DLLs
there can shadow the native DLLs a package ships. `python-magic` is the known
case: it loads `msys-magic-1.dll` and hangs in `magic_open` at import, burning
CPU while the test makes no progress. If the package ships its DLL inside the
environment (e.g. `<venv>\Lib\site-packages\magic\libmagic\libmagic.dll`), put
that directory first in `PATH` before running pytest.

The rules that keep this honest:

- Never run `npm ci`, `pnpm install` or `poetry install` through a linked
  `node_modules`/virtualenv: the install would write into the parent checkout.
  The helper installs in the cache or refuses.
- Never reuse an environment without syncing it when the lock hash differs. A
  stale environment runs the review against package versions the PR does not
  use and hides the break the review exists to catch.
- `--fast` is opt-in for Python: it lets `poetry install` apply only the delta
  to the parent checkout's environment. It mutates that environment; run
  `review_env.py restore --repo <parent>` when the review ends.
- Exit `2` means nothing to prepare (or a workspace monorepo, whose links
  cannot be shared safely); fall back to the normal install path. Exit `4`
  means the install failed; report it rather than implying tests ran.

### Environment files and shared test databases

A worktree checkout misses every gitignored file the suite needs, and the
classic one is `.env`. Copy the parent checkout's env files into the
worktree when you create it — not after a test run fails on a missing
variable:

```bash
cp -f <repo>/.env* ../.wt-pr<n>/ 2>/dev/null   # POSIX
```

Refresh it again at the start of each later round: the parent's `.env`
keeps drifting while the worktree's sits frozen, and a stale value fails
quietly where a missing one would fail loudly.

A shared test database is the same failure one level down, across
processes instead of files. When the suite creates a named database (a
`TEST.NAME` setting, pytest-django, a `--create-db` harness), give the
worktree's runs their own name:

```bash
TEST_DB_NAME=<db>_pr<n> <venv>/python -m pytest <scope>
```

Two pytest processes pointed at one test database drop and recreate it
under each other — the "cursor closed" / `InterfaceError` teardown errors
that read as flaky tests. A per-worktree name costs nothing and removes
the whole failure class.

`TEST_DB_NAME` only wins if the app reads the shell environment. Some
projects bootstrap settings from `.env` and let the file win (Celer's
`bootstrap_backend_env()` does this): the worktree `.env` silently
replaces `TEST_DB_NAME`, and pytest runs against the shared database
while claiming isolation. Use the project's shell-priority switch
(Celer: `CELER_ENV_PRIORITY=shell`) or edit the worktree `.env`, then
confirm the new database exists (e.g. in `pg_database`) before trusting
the run. The first run creates it and runs migrations; budget for that.

- If the PR touches testable behavior, run the affected domain tests before
  requesting new tests or approving.
- To run tests that only exist in the head, apply
  `git diff origin/<base>...origin/<head> | git apply --whitespace=nowarn -`
  onto a base worktree first.
- If you could not run tests, say so in chat; never imply they passed.
- Do not request tests, docs or refactors the diff already includes —
  check the file list first. Out-of-scope suggestions belong to an
  optional follow-up note.

## 5. Draft, then ask, then publish

Merge the lanes, run the verifier, then write. The body belongs to the
elephant: a lane has neither the thread nor the ledger, and a draft written
straight from a lane's report reads as a list of claims, not a review.

- Show the review body in chat first, with the suggested flag
  (`--comment` / `--request-changes` / `--approve`) stated next to the
  draft — never inside the body.
- Flag default: if at least one finding asks for a change before merge,
  use `--request-changes` and move the remaining findings out of the body
  into a follow-up issue assigned to the PR author (below). Use
  `--comment` only when nothing in the review conditions the merge; when
  torn between "important" and "real gap", pick `--request-changes` and
  say in chat it can drop to comment.
- If this session authored commits inside the reviewed head — fix-ups it
  wrote between rounds or a branch it produced end-to-end — the pass is a
  self-review: the flag caps at `--comment`, the draft says
  `self-review` next to it, and `publish_review.py --self-review` puts it
  in the ledger. Check `git log <base>..<head> --format=%an` rather than
  assuming.
- Ask whether to publish. Only after an explicit yes, publish through
  `scripts/publish_review.py`, which composes the ledger into the body and
  refuses a body it cannot read back:

  ```bash
  python scripts/publish_review.py \
    --repo <owner>/<repo> --pr <n> --flag <comment|request-changes|approve> \
    --prose <prose.md> --verdicts <verdicts.json> \
    --head <sha> --base <ref>
  ```

  `--verdicts` is `{"findings": [...]}` with the same shape the ledger
  uses; omit it for a review with no findings. The round number is derived
  from the thread, so a re-review continues the numbering. `--dry-run`
  composes and verifies without posting.

  The script checks the PR before and after posting: on an open PR whose
  `headRefOid` no longer equals `--head` or whose base differs from `--base`
  it refuses (exit 6) instead of attaching a footer to another commit —
  pass `--allow-head-moved` only when you know why. After posting it reads
  the thread back and requires a formal review by the authenticated reviewer
  with the expected round/head/flag (or an issue comment on a closed/merged
  PR); a silent fallback to conversation comment on an open PR is an error.

  Never publish with `gh pr review` directly. That was the documented way
  and it silently produced reviews with no ledger, which the watcher then
  could not resume — the loop died on exactly the reviews worth writing,
  and nothing complained at the time.
- The prose goes in `--prose`, not in the body file: if the prose contains
  a `<!-- gryphon-review-state` block the script refuses, because a second
  ledger would make the reader pick the wrong one.
- The script posts a comment instead of a review on a merged or closed PR.
  On that path, when any open finding is `medium` or `high`, it prints a
  `FOLLOW-UP REQUIRED` block with each finding. That list is not advice:
  tracked follow-up is how those findings survive the merge, so do not stop
  at "published" — create or link an issue for every item in the same turn
  (after the explicit yes that already authorized publishing). Do not rely
  on a post-merge step that usually never happens.
- If the user edits the draft, apply the edit verbatim and re-show the
  body before publishing.
- Findings that would warrant a "before merging I'd change X" but are
  not blockers (test gaps, latent footguns, follow-up refactors) become a
  GitHub issue assigned to the PR author
  (`gh issue create --repo <owner>/<repo> --assignee <author-login>`) for
  a follow-up PR — the review does not hold the merge over them and only
  references the issue. Draft the issue in chat first and create it only
  after an explicit yes. Match the repo's issue conventions — title
  prefix, sections, language — by checking a recent issue from the same
  team first. When a merge is already recommended, present the review
  draft and the draft issue(s) together so one explicit yes covers both;
  after that yes, publish the review and create the issues without asking
  a second time.
- **Never file a follow-up issue before checking what's already tracked.**
  Search open issues for the finding's theme:
  `gh issue list --repo <o>/<r> --state open --search "<keywords>"`.
  Read the issues the PR body references too (`Closes #n`, `Refs`,
  `Referencia`) — they delimit the PR's mandate, and debt from prior
  reviews often already lives there (e.g. a "review follow-up" issue
  covering the exact method your finding names). If an open issue covers
  the finding, comment the new deltas on it instead of filing a
  duplicate; create a new issue only for what nothing covers.

## Output

Group findings by risk (high, medium, low). Number every finding — that
number is its id for the rest of the PR, so it is assigned once and never
changes.

One finding per **class** of bug, not per occurrence. When the same mistake
repeats, give it one id and list every file under it; name the other sites
in the prose. Four comments for one copy-paste defect read as four problems
and cost four resolutions, and a later round cannot tell from a single file
whether the sweep happened. The author fixes the class.

For each finding give what changed and why it matters, its test
coverage, and the suggested fix. Say whether the verifier confirmed it or
it remains not verified, and keep the lane provenance (correctness, tests,
blast radius, intent) in the prose — the ledger has no column for it. End
with a merge recommendation. Keep the structure light — a few strong
paragraphs beat a long checklist.

## Graph metrics

After the review, report in chat (never in the PR body): which graph tools
ran, `context_savings.saved_tokens`/`saved_percent`, test gaps the graph
surfaced, and files the graph surfaced that a grep would have missed.

## Tips

- `semantic_search_nodes_tool` finds related code the PR may have missed.
- `gryphon measure --base <base> --head <head> --ref "PR #<n>"` logs a
  counterfactual savings entry for the `gryphon savings` dashboard.
