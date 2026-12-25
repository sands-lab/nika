# NIKA

NIKA generates and runs executable benchmarks for network troubleshooting agents. A benchmark is a set of tasks. Each task pairs an incident specification (environment, faults and traffic) with a diagnosis objective. NIKA scores detection, localization and root-cause analysis. Use `uv` for every Python dependency and command.

## Commands

| Purpose | Command |
| --- | --- |
| Format and lint | `uv run ruff format && uv run ruff check` |
| Type check ([full setup](specs/testing.md#core-type-checks)) | `uv run --group p4 --group typecheck python scripts/generate_p4_stubs.py && uv run --group typecheck pyright` |
| Offline architecture gate | `uv run pytest -q -m contract tests/ci/test_authoring_boundaries.py` |
| Current catalogs (check before changing a catalog or count) | `uv run nika env list`, `uv run nika failure list`, `uv run nika agent list` |
| Regenerate benchmark data after a contract change | `uv run nika benchmark generate` |

## Where to look

| When you | Read |
| --- | --- |
| Change what NIKA accepts, exposes, records or scores | [Specification index](specs/README.md) |
| Plan a change that spans several pull requests | [Design proposals](specs/proposals/README.md) |
| Need user-facing behavior or a how-to | [Documentation index](docs/README.md) and [glossary](GLOSSARY.md) |
| Classify a change as edition, revision or patch | [Versioning policy](VERSIONING.md) |
| Edit failures | [`src/nika/failures/AGENTS.md`](src/nika/failures/AGENTS.md) |
| Edit environments | [`src/nika/net_env/AGENTS.md`](src/nika/net_env/AGENTS.md) |
| Edit the `agent` SDK package or a harness | [Agent integration](specs/agent-integration.md) |
| Touch benchmark data or releases | [`benchmark/AGENTS.md`](benchmark/AGENTS.md) |
| Add or change tests | [`tests/AGENTS.md`](tests/AGENTS.md) |

Skills hold multi-step procedures:

| Skill | Use when |
| --- | --- |
| [nika-change-contract](.agents/skills/nika-change-contract/SKILL.md) | You change a public interface, evaluation behavior, a registry or a component boundary. |
| [nika-author-task](.agents/skills/nika-author-task/SKILL.md) | You add an environment, a failure, business traffic or benchmark tasks. |
| [nika-docs](.agents/skills/nika-docs/SKILL.md) | You write or revise `README.md` or anything under `docs/`. |
| [nika-leaderboard-submit](.agents/skills/nika-leaderboard-submit/SKILL.md) | You submit a finished release run to the leaderboard. |
| [nika-submission-audit](.agents/skills/nika-submission-audit/SKILL.md) | You audit a leaderboard submission or the trajectories of a benchmark run. |

## Invariants

Each rule names the check that enforces it. Gate names without a path are tests in `tests/ci/test_authoring_boundaries.py`.

* Do not weaken, skip, or delete tests, fixtures, release digests, or architecture allowlists to make a change pass. If an existing test or contract appears wrong, stop and report the conflict. Gate: `.github/scripts/check_pr_guardrails.py`.
* Shared code never branches on a scenario or failure name. Keep scenario- or failure-specific logic in its own files and expose it through declared capabilities. Gates: `test_shared_code_does_not_depend_on_concrete_scenarios`, `test_shared_code_does_not_name_concrete_failures`, `test_scenario_capabilities_use_closed_vocabulary`.
* Packages import only downward, and every new top-level package gets a layer. Gates: `test_one_way_package_layering`, `test_every_component_has_one_layer`, `test_static_import_cycles`.
* Private names stay inside their package, and only `nika.failures` reads private failure attributes. Gates: `test_private_names_stay_inside_their_package`, `test_no_private_failure_attribute_access_outside_failures`.
* A source file stays under 1,000 lines. Add a dynamic import to the reviewed list only after review. Gates: `test_source_files_stay_modular`, `test_dynamic_imports_are_reviewed`.
* Public API changes are deliberate and update the snapshot in the same pull request. Gates: `test_public_api_surface_contract`, `test_public_api_signature_contract`.
* NIKA writes host files only under `runtime_dir()` or `cache_dir()` from `nika.config`, or under the results directory. It never writes under `~` or a fixed `/tmp` path. Gate: `test_state_paths_are_never_resolved_at_import` checks that these paths resolve at call time. Reviewers check the location.
* Published releases never change, and generated benchmark data is regenerated, not edited. Gate: release digests in `tests/benchmark/test_release_tasks.py`.
* NIKA copies `src/agent/` into every agent sandbox. Files there must not name the host or address developers, so add no `AGENTS.md` or `CLAUDE.md` under it. Gate: `tests/agent/test_agent_isolation_contract.py`.
* `src/agent/skills/.claude/CLAUDE.md` and `src/agent/community/sade/.claude/CLAUDE.md` are prompts for agents under test, not instructions for editing NIKA.
* Telemetry, metadata and agent-visible interfaces never reveal ground truth. No gate exists, so reviewers check it.
* Commit subjects and pull request titles follow Conventional Commits. Gates: `scripts/git-hooks/commit-msg` (enable it with `./scripts/install.sh`) and the `Commit messages` CI check.

## Working rules

* Read the relevant code before you change behavior, and make the smallest change that works.
* Reuse existing NIKA abstractions. Add a helper or wrapper only when it has clear reuse value.
* Prefer decisions NIKA can make itself over a new configuration option, environment variable, CLI command or entry point.
* Update the affected contract and its tests in the same pull request as the behavior change. When the change needs design decisions, agree on the design before you write code. The [nika-change-contract skill](.agents/skills/nika-change-contract/SKILL.md) defines these changes.
* Prove executable network behavior in a real Docker-backed NIKA session. Unit tests alone do not show that an incident, traffic pattern or recovery works.
* Do not start several heavy environments (Containerlab, Kubernetes, vendor routers or size `l`) at once by hand. The benchmark runner serializes them.
* In docs and config comments, state what each option does in one or two plain sentences. Do not hard-wrap Markdown paragraphs.
* End a pull request body with `Fixes #<issue>` or `Refs #<issue>`. Omit both when there is no issue. Open issues with the forms in `.github/ISSUE_TEMPLATE/`.
* The user may ask for the same reusable practice several times. Then add it to the matching section of this file or of a scoped `AGENTS.md`. Do not record task-specific decisions.

## Research experiments

* Keep research scripts, ablations, experiment configurations and results on the `experiment` branch in a separate worktree. Never merge `experiment` into `dev` or `main`.
* Develop framework fixes, reusable runtime features and durable regression tests on a development branch. Merge them into `experiment` when needed.
* Keep regression fixtures under `tests/fixtures/`. Development tests must pass without the experiment worktree.

## Operational safety

* Close only the sessions you started, with `nika session close --session_id <id>`. Run `nika session wipe` only when the user asks, because it closes every session.
* Never delete unrelated runtime, Docker, emulator, Kubernetes or experiment resources.
* Preserve environment data, topology files, startup configs, P4 programs, manifests and traffic datasets unless the task changes them.

## Before you finish

* For an executable network change, verify the behavior in a running NIKA session. Then confirm that its resources are gone.
* Run the retained regression tests for the boundary you changed, and remove temporary or overly specific test code.
* Review the diff for unintended changes, then run `uv run ruff format` and `uv run ruff check`.
