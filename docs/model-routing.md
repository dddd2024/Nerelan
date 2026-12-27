# Context and evidence routing

Task plans declare `context_need` (input tokens) and `needs`. The host reserves
the context packet's byte budget at selection and rechecks its measured UTF-8
size immediately before execution, using a conservative one-byte/token bound.
All models must pass executor, Owner, context, modality, quota, willingness and
review-independence checks. A pin cannot bypass those checks. Unknown models
can receive prior-only work when no proven candidate qualifies, including at
difficulty 3 through 5. Such decisions record `prior_only_unproven`, tier 2 and
truthful `underpowered` evidence. Names do not establish capability. Legacy
coder, complex, planner and reviewer routing needs no calibration runner.

The following JSON files live beside `model_setup_state.json`. They contain no
credentials. Missing configuration uses conservative defaults; malformed Owner
configuration blocks selection.

`model_routing_overrides.json`:

```json
{
  "bindings": {
    "binding-id": {
      "exclude": false,
      "max_difficulty": 4,
      "tiers": {"code": 4},
      "allowed_content": ["code", "security_simulation"],
      "denied_content": ["writing"],
      "cost_class": "free",
      "notes": "Owner judgment"
    }
  },
  "models": {"openrouter/paid-model": {"cost_class": "paid_api"}},
  "connections": {"connection-id": {"cost_class": "subscription"}},
  "paid_api_windows": [],
  "reset_buffer": 0.03
}
```

`default_overrides()` returns the shipped empty template (no runtime connection
ids): the maps start empty, `paid_api_windows` is empty and `reset_buffer` is
`0.03`. Copy it beside `model_setup_state.json` to edit any decision; absent
configuration keeps the built-in defaults below.

### Paid subscriptions never go through a gateway

Claude, Codex/ChatGPT and Antigravity subscriptions run only in their official
agent (Owner decision 2026-11-23, #1743). One rule
(`platform_v1/subscription_gateway.py`) is asked at selection, by the binding
resolver, before an execution snapshot (leases, probes, reviews) and for tasks
without a binding. No pin, cost class, retry or fallback overrides it. Refused:

- a model id that names a paid provider (`codex/...`, `claude/...`, `antigravity-bridge/...`);
- a `group/` with a declared paid member, an undeclared `group/`, and a declared one of
  a subscription model family without a valid member list;
- an `auto/` id of such a family, even when declared: the gateway fills it by itself;
- a name of such a family without a provider, or with only its vendor (`openai/...`),
  on a keyless or local endpoint, whatever it signs in with.

A task without a binding is judged by the defaults, not the setting.

Native Codex and Claude Code, vendor API keys, Copilot, WorkBuddy, Trae and other
sources are not affected. A declaration is trusted: Magpie's API reports no group
members, so update `groups` whenever a group changes in Magpie. The list is a
setting, replaced as a whole (provider name to model families); a malformed file
blocks gateway dispatch:

```json
{"paid_subscriptions": {"providers": {
  "claude": ["claude", "opus", "sonnet", "haiku", "fable"],
  "codex": ["gpt", "o1", "o3", "o4"], "chatgpt": ["gpt"], "antigravity": ["gemini"]}}}
```

Content classes are task kinds or `security_simulation`; modalities belong in
`needs`. The three cost classes are routing policy classes, not measurements
of billing. An explicit Owner `free`, `subscription` or `paid_api` override
wins (binding > model > connection); it is not provider entitlement evidence.

Native CLI sessions and established WorkBuddy, WorkBuddy-AI, Trae-CN and
Copilot subscription namespaces retain their subscription policy. A model ID
ending in `:free` or `-free` no longer grants free routing just by its name.
A stored `free_status` listing is an observation, not proof of present account
eligibility. Paid or unconfirmed listing observations block automatic
name-based free classification. A bare keyless Magpie ID also does not prove a
local model. Unclassified per-token routes use the conservative `paid_api`
routing class; actual billing can still be unknown.

When resolving a task through Magpie, an expressly zero-priced model or an
active model-specific allowance/promotion can earn a free classification
only from a fresh, identified, unambiguous viable account and matching model
scope, subject to the existing paid and weekly-paced policies. Cached
entitlement evidence expires. A conflicting positive rate is not zero; a
generic promotional expiry is not a free interval. A promotion must have
an active zero-price guarantee, exact covered models (or explicit
provider-wide coverage), headroom and a non-informational window; it cannot
inherit ordinary allowance semantics just from a model-shaped window name.
Multiple fallback members do not inherit
one member's current free offer as proof for the group.

**Legacy policy boundary:** the historical Zen/SenseNova known-provider
defaults, the existing non-Magpie keyless-local default, and primary-member
group base policy remain for compatibility. They are not verified current
tariffs; an explicitly paid/unconfirmed observation defeats the automatic
free defaults, and a conflicting paid catalog entry defeats a legacy free
runtime default. A separate migration needs actual connection/model/account
evidence and Owner review before replacing those remaining assumptions.
Static Owner-window admission does not fetch provider evidence; a formerly
suffix-only network route does not enter that pool without a corresponding
explicit Owner cost policy. Runtime provider evidence is therefore not a
promise of static admission, served identity, or actual saved quota/cash.
At runtime, raw promotional windows are neither ordinary quota room nor
an ordinary quota limit. Only a validated, current, account-scoped
promotional entitlement can bypass exhausted ordinary credits, including at
the explicit-binding dispatch boundary. Promotion titles cannot hide or
impersonate ordinary windows; model-owned window names are scoped to the
observed provider/account. Genuine ordinary model quota windows still decide
for their models, and aside windows do not decide admission.
Unknown, stale and ambiguous account readings do not assert exhaustion.
The availability-probe policy and remaining static/group tariff assumptions
are unchanged.

To allow paid inference, the Owner names an active window in
`paid_api_windows` (or provides `allow_paid_api` in trusted window authority).
The window must still authorize and budget the work. Paid or unknown-risk
models never receive exploration tasks and are never probed without this
window allowance.

`model_capabilities.json`:

```json
{
  "version": 1,
  "models": {
    "deepseek-v4.1-flash": {
      "tiers": {"code": 4, "analysis": 4},
      "notes": "Owner supplied benchmark judgment; not a measured result"
    }
  }
}
```

Keys match exact model ids, optionally without the provider namespace. Capability
precedence is Owner per-binding `tiers` > measured kind/difficulty buckets > Owner
capability table > unproven tier 2 prior. Both Owner sources count as proven
without calibration. Binding `tiers` maps task kinds to integer tiers 1 through 5;
booleans and unknown kinds are rejected. `max_difficulty` remains a hard limit,
even for pins and higher explicit tiers. Measured buckets need at least three
samples; insufficient samples fall through to the Owner table or prior.
Proven qualifying candidates outrank prior fallback in automatic selection;
explicit pins still obey every hard constraint. Trait precedence is Owner override, measured observation,
catalog metadata, then conservative context/modality defaults.

Availability is distinct from catalog discovery. The existing host discovery
path records sanitized listings from every enabled connection; routing binds
their models to compatible executors and preserves existing bindings. Listings
also carry Magpie traits and native endpoints. Sanitized listings persist in
`model_catalog_observations.json`; availability remains separate. Responses-only models use the
Responses adapter and an endpoint-bound relay lease. Namespaced Claude Code
model ids are accepted only for API relay mode.

The host checks recent successful tasks or `model_availability.json`. Successful
requests and entitlement failures cache for 24 hours; transient errors for five
minutes. Probes have a global one-minute rate limit and issue only `Reply OK`
through the host credential relay. Runtime probing requires the existing live
model-control opt-in plus `REVERSE_AGENT_ROUTING_PROBES=1`, and an active
window that does not prohibit model/provider calls.

Background verification (Owner decision 2026-11-11) is on by default and is
separate from selection-time probing. While a window that permits model calls
is active, the host checks at most one unverified binding per minute with the
same `Reply OK` request, free before subscription and stronger before weaker,
and stores the result in `model_availability.json`. A paid API binding is
checked only when the window allows paid use. The first check comes one
minute after host start. It does not re-route tasks that already have a
binding; later selections, escalations and windows see the results. Turn it
off with `"availability_probes": false` in `model_routing_overrides.json` or
`REVERSE_AGENT_ROUTING_PROBES=0`. Native Owner subscriptions and Magpie `codex/*` and
`claude/*`, and native Codex/Claude Code executors are never probed. Native
accounts use existing `managed_login_ready` executor/session readiness and the
real quota guard; external executor sessions use their existing session readiness.
This is `READY`, not a fabricated successful request. No prior
work or probe is required, including for difficulty 3 through 5. Other UNKNOWN
or transient connections remain eligible, after otherwise qualifying AVAILABLE
(or native READY) candidates. A listing never proves readiness or entitlement.
Positive entitlement failures (`model_not_supported`, not-allowed, authentication
failures) exclude the pairing, including pins; recent refusals remain excluded.
Task evidence is collected once per selection, retaining the latest 20 tasks per
binding and applying observations oldest to newest. Newer observations supersede
older ones; transient observations retain any still-valid successful evidence. No startup or CI inference is enabled. Discovery failures
do not establish availability. Dispatch entitlement errors invalidate the
pairing and trigger another route without capability-failure evidence.

Refusals use the maintained patterns in `routing_inputs.py`, plus explicit
executor policy reports. Text heuristics apply only without substantive file
changes. Refusal attempts update content-class willingness, not capability.
Unknown refusal risk has a conservative 25% scoring prior; measured low-refusal
models are preferred. Retries obey the window retry budget, preserve difficulty and the original authorization statement, exclude
previous refusing model identities, and use the same or higher tier. Exhausting
the candidates produces `BLOCKED no_willing_model` with refusal evidence.

The reset-signal input is an injected read-only mapping: `state`,
`expected_reset_at` (UTC ISO or epoch), `announcement_id`, and `validated`.
Here `validated` means an official global-reset announcement, not merely a
well-formed timestamp. Explicit personal/banked grant scopes are neutral.
Until PR #1247 supplies that reader, absence/fetch failure is `UNKNOWN`.
Only a validated `PLAN_ONLY` announcement with an absolute future time drains
Codex weekly quota toward the configurable 3% buffer. It never grants capacity
or bypasses real quota checks. Drain targets are split over remaining five-hour
windows; no tasks are generated. `reset_decision(..., demand=False)` records
`NO_DEMAND`. After the stated time or on `REFRESH_QUOTA`, the host invalidates its
quota cache and reads the existing subscription-quota path before routing.
A failed refresh retains prior quota evidence and makes the forecast neutral.
Persistently low quota after 15 minutes marks the source unreliable and returns
to normal cost. Decision events record the announcement, target, buffer,
adjustment, capability source, chosen model and exclusions. Selection failures
project as blocked activity in run details.

## Calibration hook

`calibration_suite_v1.json` fixes five small real tasks and their independent
acceptance checks, covering every task kind. Run three samples per case.
`routing_capabilities.calibration_profiles` is the pure ingestion hook: it turns
versioned, independently checked outcomes into the same `task_buckets` shape as
`model_profiles.compute_agent_profiles`. Pass these profiles to `select_model`
or combine them with real-run buckets by retaining sample counts. Refusals do
not count as capability failures. The host suite runner, durable calibration
result publication, and Settings editor remain follow-ups; this change does
not run calibration models automatically. CLI exit success alone cannot set
the calibration success boolean.


Artifact review independence applies to the entire transitive dependency chain of
`artifact_input`, including the producer and shared ancestors. Every recorded
execution author in that chain is excluded after provider namespace and free-tier
alias normalization. Initial plan resolution follows dependencies regardless of
plan order; retries use persisted usage/model-selection evidence (including prior
attempts) before consulting bindings for tasks that have not executed. Missing
required ancestry fails closed. Pins and underpowered fallback cannot override
this exclusion. Without an independent reviewer meeting the required tier,
selection fails with `review_not_independent` and persists `MODEL_SELECTION_FAILED`
as blocked evidence. Review tasks without `artifact_input` retain ordinary routing.

A non-Codex artifact review is one tool-less chat request, and a binding can be the
reviewer only if its connection supports that request in one of two ways:

- an API-key OpenCode connection, through an execution-scoped host relay lease;
- a keyless gateway on this machine: an OpenCode connection with `auth_method: none`
  whose base URL is plain `http` on a loopback host with an explicit port (Magpie).
  The host calls it directly and sends no credential. The answer is checked the same
  way: the gateway must echo the requested model, one `stop` choice, no tool calls.

Any other connection is excluded from review with `review_transport_unsupported`.
Until 2026-11-10 only the first form existed, so no gateway model could review; on the
run host that left two reviewers among 183 bindings and reviews failed with
`review_not_independent` whenever the author shared their family.

The quick-start team template asks for a reviewer one capability tier above the
implement task (review difficulty 4, implement 3; Owner decision 2026-11-10, D4).

## Agent output language

Every executor prompt (OpenCode, Codex, Claude Code) asks the agent to write its
progress notes and final summary for the Owner in Simplified Chinese, so the goal
timeline reads without a translation step. Code, identifiers, file paths,
commands, commit messages, code comments and handoff files stay in English. Set
`REVERSE_AGENT_AGENT_LANGUAGE=en` (for example in `run.env.json`) to leave the
prompt without a language line. The model-review prompt, which requires strict
JSON, is not changed.
