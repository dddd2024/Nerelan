# Component freshness review — 2026-12-02

The four registry records were 34 days old when the December 2 PR check ran. All have a 30-day interval. This review records the current upstream evidence and the checks on the versions and interfaces Nerelan actually uses.

## Upstream and local evidence

Official metadata was captured at 2026-12-03 01:41 UTC (December 2, 21:41 in America/Cuiaba). The publications below are stable, non-draft releases. Each PyPI pin has a wheel and a source distribution, neither yanked.

| Registry entry | Checked-in use | Upstream observation |
| --- | --- | --- |
| LangGraph `1.0.10` | `pyproject.toml` pins 1.0.10. The coordinator runs parallel graph batches and the durable execution tests exercise the configured saver. | The project is active. Stable release 1.2.25 was published December 1. [Release](https://github.com/langchain-ai/langgraph/releases/tag/1.2.25) · [PyPI metadata](https://pypi.org/pypi/langgraph/json) |
| LangGraph SQLite checkpoint `3.1.0` | `pyproject.toml` pins 3.1.0. Durable execution constructs a SQLite saver with a restricted serializer and tests persisted execution and resume. | PyPI lists 3.1.3 as latest. [PyPI metadata](https://pypi.org/pypi/langgraph-checkpoint-sqlite/json) |
| OpenHands Agent Canvas `1.6.1` | The five files in `frontend/src/vendor/agent-canvas-v1.6.1` retain the v1.6.1 source attribution. The workspace checks exercise the vendored shell integration. | The repository is archived. Its latest stable release remains v1.6.1, published July 24. [Repository](https://github.com/OpenHands/agent-canvas) · [Release](https://github.com/OpenHands/agent-canvas/releases/tag/v1.6.1) |
| GitHub Spec Kit `compatible` | The capability registry and Goal Service describe Nerelan's own deterministic planning convention. | The project is active. Stable release v1.4.7 was published December 2. [Release](https://github.com/github/spec-kit/releases/tag/v1.4.7) |

The review retains the current pins and the `compatible` descriptor. The newer Python releases are candidates for separate compatibility validation. The Spec Kit result covers the in-repository convention. It makes no claim about running the upstream CLI.

## Checks on the current integration

- On merged main `e09520cf`, the capability registry, Goal Service, durable execution and unattended coordinator tests passed (280 tests). The intentional crash-seam test emitted one thread warning.
- The Windows frontend workspace and project-row suites passed (15 tests). The checked frontend sources and manifests have the same bytes at the deployed `2e150fd1` and merged `e09520cf` revisions.
- Installed LangGraph and SQLite checkpoint metadata matched the repository pins. The candidate upstream releases were reviewed through metadata only.

The previous review stays in each registry entry's evidence history.
