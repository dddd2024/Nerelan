# Governance v2.1 reference

Companion to [AGENTS.md](../../AGENTS.md). Read only the section the current action needs.

## Product boundaries

[PRODUCT.md](../../PRODUCT.md) defines the current outcome and scope. The adapter layer in `reverse_agent/platform_v1/` reuses native agents, Git, test tools and GitHub. Keep the user in control of scope, spending and the version they take away. Retain existing research and continuous-run behavior in isolation. Reviewing a change includes checking whether it solves the stated user problem with the simplest adequate design.

The trusted host owns one TaskStore database for task, goal, window, receipt, claim, run and publication truth. The unattended coordinator requires `REVERSE_AGENT_AUTONOMOUS=1` and an owner-activated window (bounded, or continuous per [continuous run](#continuous-run)) before doing work. Live model/API probes require an explicit Owner instruction. Provider-free startup and CI make zero model calls. Use Nerelan for new file names. Existing Python imports and environment variables are runtime compatibility interfaces.

## Why v2

Under v1 every change needed an approved Issue digest or an immutable Decision packet, a generated command plan, transition preflight, an authority snapshot in the PR body and rebinding after every push. Any movement of `main` invalidated the snapshot. By 2026-10-11 about 95 PRs were open and nearly nothing was landing. The Owner chose to simplify governance first and then let verified changes land automatically. v2 keeps the controls that protect `main`: required CI, exact-head binding, independent review, merge-commit history, no force push. It drops the per-PR paperwork.

## Required checks

| Check | Workflow | What it proves |
| --- | --- | --- |
| `baseline` | `ci.yml` | Focused governance, platform and integration suites pass on the exact head. |
| `state-gate` | `state-gate.yml` | `git diff --check` is clean for the exact PR range; no runtime/scratch paths (`.platform_v1_runtime/`, `node_modules/`, `*.sqlite3`, `__pycache__/`) and no files over 5 MB are committed; governance unit tests pass. |
| `landing-state-gate` | `state-gate.yml` | On a Ready PR, the latest trusted review verdict for the exact head is ACCEPT, or an eligible earlier ACCEPT carries over (reported as `accepted_carried_over`). On a Draft the job reports as `landing-state-gate-draft-inert`, so a Draft can never satisfy it. |

The ruleset requires the branch to be up to date with `main` before merging, so the checks always describe the exact merge candidate. Carry-over is only a review exception: `baseline`, `state-gate` and `landing-state-gate` must all be fresh and green on the current head H.

## Review verdicts

The landing gate (`python -m reverse_agent.landing_review review`) reads PR comments and reviews. A verdict is a line of the form:

```text
Nerelan-Review: ACCEPT <40-hex sha>
Nerelan-Review: REJECT <40-hex sha>
```

Rules:

- Only authors whose association is OWNER, MEMBER or COLLABORATOR count.
- Exact-head review is the default: only verdicts naming the exact current head count, so a new push normally needs a new review. The narrow carry-over exception below never overrides a trusted verdict on the exact head.
- The most recent verdict for that head wins, so REJECT after ACCEPT blocks again the next time the gate runs. The gate runs only on `pull_request` events (push, edit, Ready, Draft), not on new comments. An ACCEPT posted after marking Ready therefore needs a re-run, and a REJECT posted after a green gate only takes effect on the next run. That is why the merger re-checks with `python -m reverse_agent.landing_review verdict` immediately before merging.
- A REJECT's blocking findings persist (Owner instruction 2026-12-03, Phase 3 round 9). Once any trusted REJECT names any commit of the PR, no ACCEPT — exact-head or carried over, on a new commit, after a main merge, or on the same head — lands the PR until a later, separate trusted entry contains its own line `Nerelan-Resolved: REJECT <that sha>`. That entry must give, for each blocking finding, the evidence that resolves it (commit, test or observation). Until then the gate reports `unresolved_prior_reject`. A new REJECT of the same sha reopens it. Parsing is deliberately one-sided: REJECT lines count from every raw body, including code blocks and dismissed reviews; a resolution counts only from a non-dismissed, plain-text entry posted strictly later: if the entry contains any backtick, `~~~`, `<` or quote line, none of its resolution lines count, and the `Nerelan-Resolved` line must be its own paragraph (blank line or start/end of the entry on both sides), so examples, quotations and link titles never resolve findings. Line endings (CRLF, lone CR) are normalized first. Post resolutions as a plain comment and cite evidence without code formatting.
- For ACCEPT verdicts, quoted lines (`> ...`), lines inside fenced code blocks, dismissed or pending reviews, and entries without a timestamp never count. REJECT lines are read conservatively, as described above.
- The checker module (`landing_review.py`) runs from the PR's base commit. The bootstrap PR that introduced it is the one exception: the base has no checker, so the candidate's checker runs.
- The **workflow file itself runs from the candidate** (GitHub uses the PR's version on `pull_request` events). A PR could therefore edit `state-gate.yml` to skip the verdict step. This is why `.github/workflows/**` changes are R2 and the reviewer must read the workflow diff. Closing the gap mechanically needs a ruleset change (require workflows from `main`, or pin required checks to the GitHub Actions app), and ruleset changes need a fresh Owner instruction.
- Only PRs into `main` can land. The ruleset still lists `owner/repository-modernization-v2-planning`, but that v1 planning branch is retired; PRs into it fail `landing-state-gate` by design.

### Carry-over exception

Owner decision 2026-10-19 approved this rule as written. Exact-head precedence applies first: if any trusted verdict names the current head H, it decides, even a REJECT, and carry-over is not evaluated.

Only when H has no trusted verdict may an ACCEPT at an earlier head carry forward across verified merge-main steps. Walking from H along first parents for at most 20 steps, every step must be a merge commit with exactly two parents; the second parent must be ancestral to the already-fetched `origin/main`; the automatic merge (`git merge-tree --write-tree <first> <second>`) must be conflict-free and its tree must equal the merge commit's tree; and the diff of `origin/main` against each head must have identical content and changed paths to the diff at H. The earlier head must have a latest trusted verdict of ACCEPT, and no trusted REJECT created after that ACCEPT may name the earlier head, any traversed merge commit or H. These checks use only local Git objects; any Git error, non-merge commit, unexpected parent count, tree mismatch, different diff or excluded path fails closed and yields no carry-over.

The exception excludes any change touching `AGENTS.md`, `.github/workflows/**` or `reverse_agent/landing_review.py`. Excluded paths in either diff fail closed. Owner decision 2026-10-21 (#1310 C) narrowed the original list: other R2 paths (`docs/agents/**`, `requirements*.txt`, `pyproject.toml`, `frontend/package.json`, `frontend/package-lock.json`) may now carry over pure merge-main steps under every other condition above, because such a step leaves their diff byte-identical.

An accepted carry-over reports `accepted_carried_over`, with `accepted_head` naming the earlier reviewed head and `merge_commits` listing the traversed merge commits. It never waives CI: `baseline`, `state-gate` and `landing-state-gate` must still be fresh and green on H.

In a single-account repository the gate cannot prove who the reviewer was. It is a process control that leaves an auditable record, not a cryptographic one. The independence requirement is procedural: the reviewer must be a fresh context that did not author the change and must review the exact diff.

### In-system review (R1)

Owner decision 2026-10-21 (#1310 A): for R1 changes, the platform's own model review counts as the independent review when all of these hold: the review task's model belongs to a different model family than every author of the reviewed artifact (the router's `review_not_independent` rule); it reviews the frozen exact-head artifact diff; and the host, not the model, writes the verdict comment, with a durable operation marker (`<!-- nerelan-operation:<claim> -->`). R2 changes still need a separate session or a human reviewer, who must also confirm the change stays within the cited Owner decision.

What a reviewer does:

1. Read the full diff of the exact head against `main`, plus the PR's claims.
2. Check correctness, scope, test adequacy and the risk tier. For R2, confirm the change matches the cited Owner decision and does not weaken controls beyond it.
3. Confirm CI is green on that head, or run the relevant suites.
4. Post findings, then the verdict line.

## Landing

After ACCEPT and green checks on the current head H: mark Ready, wait for `landing-state-gate`, then run the mandatory pre-merge re-check `python -m reverse_agent.landing_review verdict --repository dddd2024/Nerelan --pr <n> --head <sha>`, followed by `gh pr merge <n> --merge --match-head-commit <sha>`. The re-check is mandatory because the gate does not re-run when new comments arrive, and the `verdict` command applies the same exact-head and carry-over logic (reporting `accepted_carried_over` with `accepted_head` and `merge_commits` when applicable). If `main` moved, update the branch with a merge from `main` (never a rebase of a shared branch), let CI rerun, and either get a fresh verdict for the new head or satisfy the carry-over conditions; CI on H is never waived. After merging, verify `main` points to the merge commit.

## Standing windows

Owner decision 2026-10-21 (#1310 D). The Owner may activate a window with `standing_renewal: {"window_hours": h, "renew_until": t}` (1 ≤ h ≤ 168; `renew_until` after the first window's expiry and at most 90 days after activation). The Owner's activation approves the policy once. When the current window of that policy expires **by time**, the host activates a successor with confirmation `STANDING_RENEWAL`, the next policy revision and exactly the same repositories, capabilities, concurrency, task, retry and budget bounds, lasting `min(h, renew_until − now)`; it records a `standing_window_renewal` receipt. RUNNING goals stranded on earlier windows of the same policy are rebound with reason `standing_window_adoption`; goals with in-flight or held work are retried later, never forced. A window that was stopped or blocked never renews; stopping any window of the policy, or revoking the policy, ends renewal immediately. Delegated and trusted-policy windows cannot carry a standing policy.

## Continuous run

Owner decision 2026-11-15 (#1538). Window expiry, the total token budget (`max_token_units`) and the task cap (`max_tasks`) are not stop conditions for an Owner continuous run and are not shown to the user. A continuous run lasts until the Owner stops it. While it runs, PLANNED goals may be admitted into it, and RUNNING goals stranded on earlier stopped or exhausted Owner windows may be adopted with their tasks and retained workspaces (the standing-renewal adoption path). Goals the Owner stopped stay stopped unless the Owner retries them.

The limits that remain are real ones: provider account quotas (5-hour, weekly, credits), which routing paces and avoids when they are exhausted; a per-attempt runaway guard that reports its reason when it trips; the concurrency setting; and a money cap whenever paid API is enabled. Usage stays recorded per task and per account. Stopping a continuous run is final for that run.

Under Owner decision 2026-11-22 ([#1718](https://github.com/dddd2024/Nerelan/issues/1718#issuecomment-7075002630)), a continuous window (including the `continuous` quick-start/supervisor preset and terminal `--continuous --land-reviewed-pr`) may also carry `land_reviewed_pr` across multiple confirmed, appended and adopted Goals on the same repository without per-Goal terminal confirmation. Ordinary R1 and recoverable code changes auto-merge once independent exact-head review, exact-head CI, matched-head merge and `main` verification pass. Self-governance R2 paths (`AGENTS.md`, `.github/workflows/**`, `reverse_agent/landing_review.py`) may also auto-merge when backed by independent challenge/refutation confirming no gate is weakened beyond the cited Owner decision.

Bounded non-continuous windows, delegated and trusted-policy windows, `max_retries` semantics (Owner decision 2026-11-12 B), independent review, exact-head CI, matched-head merge, the provider-free CI rule, and strict R3 actions (auth/credential changes or exports, extra spend, unpreserved/destructive deletions, expanded external permissions, public deployment, ruleset changes, tags/releases, untrusted binaries) remain separately gated.

## Bounded operational grants

Under Owner decision 2026-11-24 ([#1718](https://github.com/dddd2024/Nerelan/issues/1718)), active Owner-authorized local supervision covers five reversible, recoverable operational classes without adding a new authorization subsystem or asking per-action confirmation:
1. **Local host upgrades**: deploying CI-green, independently reviewed `main` locally when `0` tasks are `RUNNING`, with a consistent DB/config backup recorded beforehand, post-restart health check, and rollback if verification fails.
2. **Ordinary-fault host restarts**: restarting an already accepted local host or its watchdog against the same `TaskStore` after recoverable crashes or stalls (preserving journal/fencing checks for unknown external effects).
3. **Safe workspace reclaim**: running workspace reclaim in `apply` mode strictly with `preserve=1` so unmerged work is saved under `refs/nerelan/reclaimed/` before removal.
4. **Isolated research-host window renewal**: renewing time-bounded execution windows on Owner-approved isolated research hosts without widening repository, concurrency, or `push:false` bounds.
5. **Normal dispatch and gated landing**: task dispatch, authorized cross-model/provider switching within spend caps, recoverable failure retries, and PR merges meeting exact-head CI, independent review and matched-head merge gates.

Any operational grant outside those reversible classes requires an explicit Owner instruction naming the repository, allowed operations, environment/host and data paths, version or accepted-version rule, expiry, concurrency/retry/cost limits and stop/revocation conditions, recorded in existing execution evidence before use. If bounds or preconditions (such as `0` running tasks, backup, health check or `preserve=1`) cannot be verified, park the action; this document relies on existing host checks rather than building a separate runtime permission engine.

This policy never authorizes strict R3 operations — account auth or credential changes/extraction, extra paid spend, irreversible or unpreserved (`preserve=0`) data deletion, expanded external permissions, public/remote deployment, tags/releases, ruleset bypass, CI provider calls, shared-history rewriting or untrusted binary execution — and never waives independent review, exact-head CI, matched-head merge, budgets or evidence. Earlier one-PR and one-use grants outside these five classes retain their original expiry and bounds.

## Park and continue

Owner decision 2026-10-21 (#1310 E). A failing required check, a REJECT, or unexplained scope or base drift parks the affected item: record the exact reason on its PR or Issue (or as task/landing state) and move on to other eligible goals. An R3 action without a covering Owner instruction stops work requiring that authority, not other eligible work. Owner revocation stops all work it revokes. Explicit bounded operational grants follow [AGENTS.md](../../AGENTS.md#bounded-operational-grants); an optimization goal does not create one.

## Delegation record

- 2026-10-11, Owner `dddd2024` in chat: Claude becomes sole developer; Codex no longer participates; Claude may use Nerelan itself for development and acts as supervisor. Historical restriction, superseded by the vendor-neutral role below.
- 2026-10-11, Owner `dddd2024` in chat, choosing between explicit options: "先简化治理再自动合并" (simplify governance first, then merge automatically), and permission to close superseded PRs.
- Earlier Owner delegation to the Codex controller, recorded under v1, was superseded by the 2026-10-11 decision; it is not a current authority source.
- 2026-10-21, Owner `dddd2024` in chat: "approve governance changes A, C, D and E as proposed; implement them as one R2 PR citing this decision" (#1310). B, F and G were not approved.

- 2026-11-04, Owner `dddd2024` in chat: after authorizing PR #1374 landing, clarified "我的意思是现在的agent.md已经影响了我们长时间无人运行的目标了". This amendment addresses vendor-locked development, redundant per-PR ceremony and all-work stoppage. The developer role is vendor-neutral; ordinary development authorization continues within its bounds. The bounded operational grant policy requires a separate explicit scoped Owner instruction before any covered R3 action; it creates no standing grant and does not expand the consumed PR #1374 authorization.

- 2026-11-15, Owner `dddd2024` in chat: "我认为现在这个执行窗口，时间和token上限其实已经不重要了，正常的agent工具也没这个，同时这对用户也不是很友好", then accepted the supervisor's proposal ("Yes, as proposed"): no window expiry, token budget or task cap; keep account quota, a per-attempt runaway guard, concurrency, a paid-API money cap and a stop switch (#1538). Recorded as [continuous run](#continuous-run).
- 2026-11-24, Owner `dddd2024` in chat (#1718): approved simplifying bounded continuous authorization to cover five reversible local operational classes (preflight/backup/rollback-backed local upgrades when 0 tasks are `RUNNING`, ordinary-fault host restarts, `preserve=1` safe workspace reclaim, bounded window renewal for isolated research hosts, and normal dispatch/model-switching/recovery/gated landing) without creating a new authorization subsystem, while keeping auth/credential changes, extra spend, unpreserved data deletion, expanded external permissions, tags/releases, public deployment, ruleset changes and untrusted binaries under explicit R3 Owner confirmation.

Ordinary development delegation covers ordinary R1/continuous development and only the bounded local classes above within their preconditions. No credential extraction/change, extra paid spend, unpreserved deletion, expanded external permission, release, public deployment or other strict R3 authority is inferred from this amendment; no separate runtime permission system is introduced. Independent review and all CI/landing gates remain mandatory, including a separate-context R2 review confirming this amendment stays within the cited Owner direction.

## Worktree guards

Before staging, list the tree and stage only the files the change owns. Untracked runtime scratch stays untracked. Before removing a stale worktree or clone, preserve its uncommitted diff (for example `git stash create` plus a `backup/*` ref, or a patch file) and keep its branch. Never use `git clean`, `reset --hard` or bare `git stash`, which uses the stack shared across worktrees, to make a tree look clean.
