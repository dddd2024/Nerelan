# Frontend/backend compatibility inventory (#1269)

Inventory version: **2026-12-11.v1**
Baseline head inspected: `4259f97cf9bf2d29b7470356f055d20586cebb6e` (`main`)
Scope: the Owner-visible surfaces of the Windows desktop client on `main`, compared
against the host that actually answers them.

This inventory is **source-read evidence**, not a runtime capture. Every row was
checked by reading the frontend module and the backend module that serves it on
the baseline head above. Rows whose behaviour could only be proven by running a
host are marked `not independently tested` and say why.

## How to read the columns

- **Source path** — the frontend file that owns the representation.
- **API path** — the host endpoint the frontend actually reads or writes.
- **Actual flow** — what the host does with that request, in the host's own terms.
- **UI representation** — what the Owner sees today.
- **Screenshot discrepancy** — the drift the Owner reported on 2026-10-19, or
  `none observed`.
- **Owner impact** — what the drift costs the Owner.
- **Corrective task** — where the fix landed, or the issue that still owns it.
- **Independently tested contract** — the test that pins the contract, or the
  explicit statement that no such test exists yet.

## 0. Host baselines the UI must distinguish

| Fact | Value | Source | UI consequence |
|---|---|---|---|
| Model Control API base | `http://127.0.0.1:8765/api` | `frontend/src/lib/model-control-client.ts:41` (`DEFAULT_MODEL_CONTROL_API_BASE`) | The settings surfaces read a *different* process from the task API. |
| Task / Platform API base | `http://127.0.0.1:8766` | `frontend/src/lib/task-client.ts:68`, `frontend/src/lib/platform-client.ts:684` | Task creation, goals and platform status come from this one. |
| Platform service identity | `reverse-agent-platform-v2` | `reverse_agent/platform_v1/task_service.py:1416` (`_platform_status_response`) | The usage page must name the backend it read, not just the numbers. |
| Instance identity | `{id, kind}` from `/api/platform/status` | `reverse_agent/platform_v1/task_service.py:1417` (`_instance_metadata`) | A screenshot cannot prove which workspace answered. |
| Magpie default state | `MAGPIE_DISABLED` / `magpie_not_enabled` | `reverse_agent/platform_v1/magpie_launch.py:112`, `reverse_agent/model_access/resources.py:38` | "Magpie unavailable" means *switched off*, not "the account has no usage". |

**Deployed-version caveat (still open).** The Owner's Windows checkout was
reported 33 commits behind `origin/main`, with a preview frontend on
`localhost:4273` and services on `:8865`/`:8866`. The port pair does not match
this baseline's `:8765`/`:8766`, so the screenshot was very likely taken
against a **preview or stale build**, not this head. The UI therefore has to
display the origin it read rather than assert a version. Diagnosing that
machine is **not done** here: it needs access to the Owner's live machine and
their approval, and the task's execution sequence puts it in P0-1.
## 1. Task creation

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/components/goal-composer.tsx` | `POST /api/goals` then `/plan` then `/approve` then `/launch` | `orchestration_mode: "agent_team"` with `binding_ref: ""`; the planner splits the Goal and `model_router.select_model` picks a binding **per step** (`reverse_agent/platform_v1/goal_service.py:1105`, `reverse_agent/platform_v1/model_router.py:440`), recording `MODEL_SELECTED` with the real binding | Goal composer offers "自动（按任务选择 Agent 和模型）" | none observed | The routed path existed but was not the obvious default | #1269 (kept, made the reference path) | `frontend/tests/goal-start-recovery.test.ts` and the goal start pipeline tests |
| `frontend/src/components/new-task-composer.tsx` | `POST /api/tasks` (single) or `POST /api/goals` (auto) | `POST /api/tasks` accepts only `executor_kind` in `{deterministic_fixture, opencode, codex, claude_code}` and dispatches on one **pinned** `binding_ref`; it never consults the router (`reverse_agent/platform_v1/task_service.py:1353-1390`) | Previously: fixed executor radio first, OpenCode binding required, `bg-black/80` overlay | **Yes** — the modal led with a fixed executor and demanded a binding | The Owner was told to pick a model the host can route by itself | #1269 (this change) | `frontend/tests/new-task-composer-routing.test.tsx` (auto default, advanced pin, agent-team body), `frontend/tests/task-routing.test.ts` |
| `frontend/src/lib/task-routing.ts` | — | Pure contract: the automatic path and the pinned path are different types so the UI cannot label a pinned Task "automatic" | — | — | Prevents a future relabel of a pinned task as "auto" | #1269 | `frontend/tests/task-routing.test.ts` |
| `frontend/src/hooks/use-auto-route.ts` | `POST /api/goals` (via `startGoal`) | Reuses the Owner-approved start pipeline, including the window activation; `operationId` is the submit idempotency key | Automatic submit starts a Goal, not a Task | — | Keeps the Owner's approval and execution authority on the routed path | #1269 | `frontend/tests/new-task-composer-routing.test.tsx` asserts the `POST /api/goals` body |

### Not done here

`POST /api/tasks` itself still cannot route by task traits. Only the agent-team
Goal path can. That is a **backend** capability gap; the issue text forbids
relabelling the single-task endpoint as "auto", so the frontend routes to the
Goal path instead of pretending the Task endpoint routes.

## 2. Task lifecycle, permissions and edit

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/components/permission-selector.tsx`, `frontend/src/lib/profile-mapper.ts` | `permission_profile` and `policy_ref` on `POST /api/tasks` and `POST /api/goals` | The host stores the permission profile and the serialized policy; the policy is authority, the profile is a request | Permission selector inside the composer, `AuthorizationSummary` below it | none observed | none | — | `frontend/tests/policy-serialization.test.ts`, `frontend/tests/agent-policy-editor.test.tsx` |
| `frontend/src/components/task-detail.tsx`, `frontend/src/routes/approvals.tsx` | `GET /api/tasks/{id}`, `GET /api/goals/{id}` | Read-only run read model | Approvals and task detail pages | none observed | none | — | `frontend/tests/approvals.test.tsx`, `frontend/tests/task-first-lifecycle-states.test.tsx` |
| `frontend/src/components/task-project.ts` | `repository` field on `POST /api/tasks` | The host defaults an empty repository to `dddd2024/reverse-agent` (`task_service.py:1366-1367`) | Repository picker in the composer, fail-closed when empty | none observed | A silent default repository can send work to the wrong place | #1269 (the composer requires a repository on both paths) | `frontend/tests/repository-selection.test.tsx` |
## 3. Settings: connections, accounts and authentication

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/routes/settings.tsx` (`section="resources"`), `frontend/src/components/connection-binding-editor.tsx` | `GET`/`PUT` `http://127.0.0.1:8765/api/connections...` (Model Control) | Connection id, name, provider, base URL, auth method and credential reference live on the host; the API key only travels to the model control service and is never stored in the browser | "新建连接" form; the id and name were typed by hand | **Yes** — the Owner had to hand-enter a binding id, executor and model id | Setup looked like a developer task rather than a resource setup | #1269 (auto-fill from provider and base URL, `frontend/src/lib/connection-identity.ts`) | `frontend/tests/connection-identity.test.ts`, `frontend/tests/connection-binding-flow.test.tsx` |
| `frontend/src/components/connection-binding-editor.tsx` | `GET`/`POST` `.../api/connections/{id}/account-auth`, `/account-auth/start`, `/account-auth/callback`, `/account-auth/cancel`, `/account-auth/logout` | Account login is host-owned; the browser only forwards a transient code | ChatGPT and Claude login block in the connection editor | none observed | none | — | `frontend/tests/connection-binding-flow.test.tsx`, `frontend/tests/accounts.test.tsx` |
| `frontend/src/routes/settings.tsx` (`section="models"`) | `GET http://127.0.0.1:8765/api/bindings...` | The host still stores Binding as the execution reference (binding id, model id, executor id, connection id) | **Read-only catalog**; hand-editing moved to "高级配置" | **Yes** — "新建绑定" was in the ordinary flow | The Owner expected resources to be managed automatically, not bound by hand | #1269 (Binding type kept; editor hidden behind advanced compatibility) | `frontend/tests/settings-sections.test.tsx` |

### Not done here

The Binding backend type was **not** removed and no migration acceptance was
attempted. The issue explicitly forbids deleting it before independent migration
acceptance, so it stays as the host's execution reference and is only hidden
from the ordinary workflow.

## 4. Usage, quota and resources

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/hooks/use-model-access.ts` (`useResources`), `frontend/src/lib/resources.ts` | `GET http://127.0.0.1:8765/api/resources` | The host returns per-connection `credential`, `token_usage`, `observed_usage`, `quota`, and per-binding `observed` outcome counts; the frontend normalizer was **dropping** `observed` and `observed_usage` | `frontend/src/components/resource-overview.tsx` | **Yes** — "0 tokens / unknown cost" and `magpie_not_enabled` shown as one undifferentiated "unavailable" | The Owner could not tell a measured zero from a missing measurement | #1269 (normalizer keeps `observed`/`observed_usage`; `frontend/src/lib/usage-diagnostics.ts` derives one explicit state per source) | `frontend/tests/usage-diagnostics.test.ts`, `frontend/tests/resource-diagnostics.test.tsx` |
| `frontend/src/components/resource-diagnostics.tsx` | `GET http://127.0.0.1:8765/api/resources` and `GET http://127.0.0.1:8766/api/platform/status` | Names the service, the instance and the API base the reading came from; the states are `OBSERVED`, `ZERO`, `STALE`, `UNKNOWN`, `DISABLED`, `UNREACHABLE`, `NO_ACCOUNT` | "数据来源与状态" block under the usage page | **Yes** — no origin was shown at all | The Owner could not tell which backend answered, nor how old the reading was | #1269 | `frontend/tests/resource-diagnostics.test.tsx` |
| `frontend/src/routes/settings-sections.tsx` (`SettingsUsagePage`) | `GET http://127.0.0.1:8765/api/resources` | The usage page is a read model; switching sections never migrates an account or changes the model route | Usage page with the diagnostics block | none observed | none | — | `frontend/tests/settings-sections.test.tsx` |
| `frontend/src/routes/accounts.tsx`, `frontend/src/lib/quota-reset.ts` | `GET http://127.0.0.1:8766/api/platform/accounts` | The account pool is the host's own account view; quota resets are host events | Account pool page with health and reset rows | none observed | none | — | `frontend/tests/accounts.test.tsx` |

### Not done here

No reading in the UI is derived from a model name, and no cost number is
invented. Cost stays an estimate from the host's price table, labelled as such.

## 5. Model routing profiles and capability claims

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/components/model-catalog.tsx`, `frontend/src/lib/capability-presentation.ts` | `GET http://127.0.0.1:8765/api/resources` (binding `observed`) | The host observes raw outcomes per binding (attempts, ok, failed, timeouts, rate-limited); the *calibrated* per-kind table (#1248) does not exist yet | Each model with its evidence label and sample size: 未验证 / 先验（未验证） / 已观测 | **Yes** — legacy model internal and name-based ratings still showed | The Owner was shown ability ratings the host never measured | #1269 (no tier or ability claim; `exactModelEntry` refuses substring matches) | `frontend/tests/capability-presentation.test.ts` |
| `reverse_agent/platform_v1/model_router.py` | — | `select_model` scores on availability, quota, cost, success and speed; `prior_only_unproven` is a truthful outcome | Not surfaced as a rating | none observed | none | #1248 (still open: the measured, Owner-editable calibration table) | — |

### Not done here

`#1248` is still open. The catalog deliberately shows **no** tier, and says so
in the UI, so the calibration is not faked ahead of its implementation.
## 6. Queue and agent team

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/routes/settings-sections.tsx` (`SettingsAgentsPage`), `frontend/src/components/agent-team-editor.tsx` | `GET http://127.0.0.1:8765/api/bindings...` | The team roster maps a role to an executor and a binding; the host dispatches by role | Agent team editor | none observed | none | — | `frontend/tests/agent-team-editor.test.tsx` |
| `frontend/src/components/goal-thread.tsx`, `frontend/src/lib/goal-thread.ts` | `GET /api/goals/{id}/timeline` | The run timeline is the host's record; `MODEL_SELECTED` carries the binding the host actually used | Goal thread shows the selected model | none observed | The Owner can see the real binding after the fact | — | `frontend/tests/goal-thread.test.ts` |

## 7. Magpie

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/components/magpie-settings.tsx` | `GET`/`POST` `http://127.0.0.1:8765/api/magpie` and siblings | Magpie is default-off; the host reports `MAGPIE_DISABLED` or `magpie_not_enabled` until the Owner enables it | Magpie settings block on the resources page | **Yes** — shown as one "不可用" | The Owner read "unavailable" as "no usage anywhere" | #1269 (explicit disabled, configured and unreachable states with a guided action) | `frontend/tests/magpie-settings.test.tsx`, `frontend/tests/usage-diagnostics.test.ts` |
| `frontend/src/components/settings-migration-status.tsx` | `GET http://127.0.0.1:8765/api/magpie` | The migration status never claims that an observed Magpie means routing was migrated | Migration status block | none observed | none | — | `frontend/tests/settings-sections.test.tsx` |

## 8. Available executors

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/hooks/use-model-access.ts` (`useExecutors`) | `GET http://127.0.0.1:8765/api/executors` | The host lists the executors it can actually run, and whether each is ready | Executor list in the advanced editor | none observed | none | — | `frontend/tests/model-access-client.test.ts` |

## 9. Accounts and authentication

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/routes/accounts.tsx` | `GET http://127.0.0.1:8766/api/platform/accounts` | The pool monitor's own view; read-only | Account pool page | none observed | none | — | `frontend/tests/accounts.test.tsx` |
| `frontend/src/components/connection-binding-editor.tsx` | `.../api/connections/{id}/account-auth...` | The host owns the session; the browser holds no credential | Login block per connection | none observed | none | — | `frontend/tests/connection-binding-flow.test.tsx` |

## 10. Codex / Claude quota reset signals

| Source path | API path | Actual flow | UI representation | Screenshot discrepancy | Owner impact | Corrective task | Independently tested contract |
|---|---|---|---|---|---|---|---|
| `frontend/src/lib/quota-reset.ts`, `frontend/src/routes/accounts.tsx` | `GET http://127.0.0.1:8766/api/platform/accounts` and its `quota_resets` | The host emits a reset event with the used percentage before and after | Reset rows on the account pool page | none observed | none | — | `frontend/tests/accounts.test.tsx`, `docs/codex-reset-signals.md`, `docs/claude-reset-signals.md` |

## 11. Verification status of this inventory

| What was verified | How |
|---|---|
| Frontend module behaviour | The `frontend` Vitest suite; see the change report for the exact command and result. |
| Backend behaviour | **Source read only.** No backend test was executed in this run. |
| Live host behaviour | **Not verified.** No host process was started and the Owner's Windows instance was not touched. |
| Independent review | **Not performed.** The authoring agent cannot supply its own verdict. |
| End-to-end `MODEL_SELECTED` with a real binding | **Not performed.** The frontend test asserts the `POST /api/goals` body that makes the host route; the host-side selection was not exercised against a live Model Control. |
