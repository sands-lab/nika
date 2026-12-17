# NIKA

NIKA is a platform for generating and running executable benchmarks for network troubleshooting agents. A benchmark is a set of tasks. Each task combines an incident specification (network, faults and workload) with a diagnosis objective. Python dependencies and commands use `uv`.

Start from the [documentation index](docs/README.md). Use the [specification index](specs/README.md) to find the contract and tests for a change. Before changing catalogs or counts, run `uv run nika env list`, `uv run nika failure list` and `uv run nika agent list`.

## Development rules

* Read the relevant code before you change behavior, and make the smallest change that works.
* Reuse existing NIKA abstractions instead of building parallel implementations. Add helpers, wrappers, or abstractions only when they have clear reuse value.
* Drive synthesis and verification by declared capabilities and specifications, without scenario-name branches. Cover all applicable deployment profiles in the selected benchmark inventory and report unsupported capabilities explicitly.
* Prefer established deterministic synthesis and verification tools for configuration decisions; keep authored requirements independent of generated outputs.
* Preserve benchmark reproducibility, ground truth, telemetry semantics, and backend neutrality.
* Do not weaken tests to make a change pass.
* Keep scenarios and failures decoupled: scenario- or failure-specific adapters, helpers, and compatibility branches live in that scenario's or failure's own files, not in shared framework code.
* Write [docs/](docs/README.md) for people completing a task. Give the shortest working path, the expected result and any action the reader must take. Keep development details out of guides. Write [specs/](specs/README.md) for implementing agents and reviewers. State the caller, invariants, error behavior and acceptance checks precisely. Before changing a public interface, evaluation behavior or a boundary between components, write the design and verification plan in the draft PR and get it approved before writing code, as described in [Change a contract](specs/README.md#change-a-contract). Use a [proposal](specs/architecture.md) for changes spanning multiple PRs. Review designs and finished changes with fresh-context reviewers that see only the design, specs and code.
* Update the affected contract and its tests in the same PR as the behavior change. For a behavior-preserving refactor, cite the unchanged contract and the evidence that it still holds. Keep proposed APIs out of current guides.
* Express interfaces in types or protocols, check external input with the shared schema, and test observable guarantees through their callers. Link to these definitions from the spec and explain the semantics that the code alone cannot convey.
* Write human-facing documentation with the [NIKA documentation skill](.agents/skills/nika-docs/SKILL.md), and use the terms in the [glossary](GLOSSARY.md).
* In documentation and config comments, state what each option does in one or two plain sentences, without defensive or reassuring narration. Do not hard-wrap Markdown paragraphs; let Markdown wrap them.
* Prefer decisions NIKA can make itself over new configuration options or environment variables.
* Keep every file NIKA creates on the host (state, caches, logs, locks, intermediate results) under the state directory from `nika.config` (`runtime_dir()`, `cache_dir()`) or the results directory, never under `~` (`~/.cache`, `~/.local`, `~/.config`) or fixed `/tmp` paths; only cross-checkout host locks and paths that must not identify NIKA may live elsewhere.
* Do not add a CLI command, subcommand, or second entry point when an existing command or interface already does the job. Add one only when it is necessary or clearly more convenient, because each one is another interface to version, document, and test.
* When the user repeatedly asks for the same reusable coding or workflow practice, add it to the matching section of this file. Do not record task-specific decisions.

## Research experiments

* Keep research scripts, ablations, experimental configurations, and results on `experiment` in a separate worktree.
* Do not merge the experiment branch into `dev` or `main`.
* Keep reusable runtime features, release validation tools, and durable regression tests in the development workflow.
* Develop framework fixes on a development branch and bring them into the experiment branch when needed.
* Keep regression fixtures under `tests/fixtures/`. Development tests must run independently of the experiment worktree.

## Commit and pull request messages

Commit subjects and pull request titles follow Conventional Commits: `type(scope): imperative summary`, where the type is one of `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `chore`, `ci`, `build`, or `revert`. The [`commit-msg` hook](scripts/git-hooks/commit-msg) rejects other subjects, except the ones Git writes for local merges and `fixup!`/`squash!`/`amend!` commits (`./scripts/install.sh` enables it). The `Commit messages` CI check applies the same rule to every pull request commit and title, and also rejects fixup commits, so squash them before merging.

* The pull request title is the Conventional Commit line without a PR number. The merge commit subject is that line followed by `(#<PR number>)`.
* The body is a short summary followed by `Fixes #<issue>` (or `Closes` or `Resolves`) so the merge closes the issue. Use one keyword per issue. When the work only contributes to an issue, write `Refs #<issue>` instead; it links the issue without closing it. Omit both when there is no issue.

## Writing issues

When you open an issue, including through the CLI or API, follow the matching form in [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) and use its section headings. Omit empty optional sections.

## Leaderboard submissions

Submit with the [leaderboard submission skill](.agents/skills/nika-leaderboard-submit/SKILL.md). Name package directories `YYYYMMDD_<framework>_<model>`, with normalized public harness names, for both scores and Hugging Face trajectories. Do not add model release dates or prices; the leaderboard repository resolves them after merge. Confirm that the `model-metadata` and `validate` checks pass.

## Tasks and failures

* Ground environments and failures in real network incidents, standards, vendor practice, or established failure modes.
* Model a failure as a root cause, not a symptom.
* Keep environments minimal while preserving realistic reproduction and diagnosis.
* Do not add telemetry, metadata, or interfaces that leak ground truth.
* Follow the `Failure` model, failure taxonomy, registry, and RCA conventions in [Create benchmark tasks](docs/development/creating-benchmark-tasks.md).
* Put failure logic shared across domains in `src/nika/failures/support/`, not in a concrete registered failure.
* Keep environment synthesis and formal-validation experiments opt-in during development, and leave the normal benchmark startup path unchanged unless asked.
* Use established synthesis and verification tools within their supported semantics. Document the original requirements, the responsibilities NIKA keeps, and the verification limits, and keep the workflow capability-based across environments.

## Benchmark contracts

Changes to environment/failure compatibility, taxonomy, root-cause identity, ground truth, registries, or benchmark tasks are benchmark contract changes. After such a change, regenerate the derived artifacts (`uv run nika benchmark generate`) and review the diff. Do not edit generated benchmark data by hand unless explicitly required. Published benchmark releases do not change.

Classify every change by its effect on evaluation as an edition, revision, or patch under the [versioning policy](VERSIONING.md). A change that alters what the agent encounters or how its answer is scored needs a new benchmark revision, even when it lives entirely in the orchestrator.

## Testing

Executable network behavior needs real Docker-backed NIKA end-to-end runs; unit tests alone do not show that an incident, traffic pattern, or recovery works. For changes to environments, failures, traffic, telemetry, runtime, or backends:

* Start a real NIKA session and exercise the normal workflow.
* Use `nika exec` to inspect network state inside containers.
* Check observable behavior: connectivity, routes, protocol sessions, counters, traffic, telemetry, failure symptoms, and recovery.
* Prefer real protocol and runtime behavior to mocks or synthetic substitutes.

Run independent end-to-end tests in parallel when it is safe. The benchmark runner already runs heavy environments (Containerlab, k8s/llmd/XRd/RouterOS, and topology size `l`) one at a time through `heavy_batch_size: 1`; do not stack several heavy environments by hand in ad-hoc scripts.

Use unit tests for stable, isolated logic such as parsing, schemas, deterministic transformations, compatibility rules, and pure algorithms. [Testing](docs/development/testing.md) describes the suite layout, the required pytest tier markers, and the CI jobs.

Share acceptance assertions across specification-driven experiments. Keep environment differences in declared specifications and deployment parameters, not in separate test workflows.

Follow the [test contracts](specs/testing.md). Check related effects of one action together. Before adding a test, look for existing coverage and extend it when the setup and guarantee match. Keep a small durable regression set that covers user-visible behavior, important failure modes, benchmark contracts, and reusable core logic. Do not add permanent tests that only mirror implementation details or raise coverage. Temporary tests and helpers are fine during development; remove them when the feature is done.

A test that creates external resources must clean up only what it owns, including on failure. Use NIKA lifecycle commands such as `nika session close` instead of manual Docker or emulator cleanup.

## Before you finish

* For executable network changes, verify the intended behavior in a running NIKA session.
* Confirm that the retained regression tests pass and that test-created resources are gone.
* Remove temporary or overly specific test code.
* Review the diff for unintended changes.
* Run `uv run ruff format` and `uv run ruff check`.
* If you are about to push a commit on a PR, and if `README.md` or `docs/` changed, apply the [NIKA documentation skill](.agents/skills/nika-docs/SKILL.md) to sanitize the doc and make it consistent with changes and user's expectations.

A test is not complete if its assertions pass but its resources remain, or if it does not exercise the intended runtime behavior.

## Operational safety

* Never delete unrelated runtime, Docker, emulator, Kubernetes, or experiment resources. Close your own sessions with `nika session close --session_id <id>`; reserve `nika session wipe` for when the user asks for it, because it closes every session.
* Preserve environment data, topology files, startup configs, P4 programs, manifests, and traffic datasets unless the task changes them.
