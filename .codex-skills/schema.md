# Nerelan skill registry

The repository registry maps a skill name to its tracked `.codex-skills/<name>/SKILL.md`. The directory, key and frontmatter name agree. The registry and frontmatter share the same version, status and scope.

```yaml
name: nerelan-iteration
description: Execute or audit explicitly scoped Nerelan product work. Not for unrelated questions, legacy workflows or sample solving.
version: 2
status: active
scope: generic_workflow
owner: Nerelan
last_reviewed: "2026-12-16"
```

Use `python tools/audit_codex_skills.py` to check the registry. Inspect the proposed local sync with `tools/sync_codex_skills.ps1 -DryRun`. Updating the checkout leaves installed skills alone.

Ordinary development uses [AGENTS.md](../AGENTS.md) and [PRODUCT.md](../PRODUCT.md). A registered sample profile stays opt-in. Keep changing facts in task records and evidence. Do not load historical reports or start probes by default.
