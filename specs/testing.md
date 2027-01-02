---
scope:
  - tests/**
  - pyproject.toml
  - pyrightconfig.json
  - .github/workflows/ci.yml
tests:
  - tests/conftest.py
  - tests/ci/test_plan.py
  - tests/ci/test_authoring_boundaries.py
status: implemented
---

# Test contracts

A regression test must distinguish a valid implementation from a specific user-visible failure. Choose the narrowest tier that can observe the guarantee. [Run the checks](../docs/development/testing.md) from the repository root.

## Collection and ownership

[Pytest collection](../tests/conftest.py) rejects tests without a tier marker or with multiple tier markers. The [marker list](../pyproject.toml) defines additional requirement markers (`live`, `sandbox`, `ci_smoke`, `nightly`). A missing prerequisite or a deselected test supplies no evidence for that path.

| Tier | Required observation | Boundary |
| --- | --- | --- |
| `unit` | A deterministic output or rejection for a specific input | Local computation, no external service |
| `contract` | Accepted inputs, rejected inputs, stable IDs, permissions, or artifacts through a caller | Offline; use an independent expectation for published data |
| `integration` | A real backend or service produces the intended state | Inspect that state directly and release all owned resources |
| `e2e` | A complete workflow produces the expected result and cleans up | Use the public entry point and real dependencies for the behavior under test |

The [engine lifecycle tests](../tests/benchmark/test_engine_fence.py) run against the working server and [published protocol and server fixtures](../tests/fixtures/benchmark/engines/), including in shallow checkouts. For each historical pin, copy the two files from `git show PIN:src/nika/benchmark_engine/FILE.py` verbatim and record their SHA-256 digests in the test. Missing or modified fixtures fail the suite.

Local integration and end-to-end tests may skip when Docker is unreachable. [CI](../.github/workflows/ci.yml), [nightly](../.github/workflows/nightly.yml), and [engine verification](../.github/workflows/release-engine-verify.yml) lab jobs must pass `--require-docker` and use the shared `docker_daemon` fixture. Fail if the daemon is unreachable at collection or setup, and propagate connection failures during execution. Never decide Docker availability in a collection-time skip marker. Independent prerequisites such as kernel VRF support and empty shards may still skip. Unit and contract tests must fail on unexpected Docker connections.

## CI gates

All static, packaging, offline, and commit checks live in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) and [`.github/workflows/commit-messages.yml`](../.github/workflows/commit-messages.yml):

| Gate | Workflow / config | Scope and required behavior |
| --- | --- | --- |
| Ruff format and lint | [`ci.yml`](../.github/workflows/ci.yml) (`unit-contract`) and [`pyproject.toml`](../pyproject.toml) | Runs `ruff format --check` and `ruff check` over `src`, `tests`, `scripts`, and `sdk`. The `[tool.ruff]` tables in `pyproject.toml` define the selected and ignored rules. |
| Pyright `standard` type check | [`ci.yml`](../.github/workflows/ci.yml) (`unit-contract`) and [`pyrightconfig.json`](../pyrightconfig.json) | Generates P4 message stubs via [`scripts/generate_p4_stubs.py`](../scripts/generate_p4_stubs.py) and runs Pyright in `standard` mode (Python 3.12) across `src/nika`, `sdk/python`, `scripts`, and the bundled `src/agent/` packages (`src/agent/*.py`, `byo`, `cli`, `community`, `llm`, `runtime`, `sdk`, `skills`, `utils`). |
| Workflow lint | [`ci.yml`](../.github/workflows/ci.yml) (`changes`) and [`.github/actionlint.yaml`](../.github/actionlint.yaml) | Runs a pinned `actionlint` over every workflow (`-shellcheck= -pyflakes=`, without ShellCheck or pyflakes). |
| Standalone Python SDK wheel and smoke | [`ci.yml`](../.github/workflows/ci.yml) (`unit-contract`) and [`sdk/python/hatch_build.py`](../sdk/python/hatch_build.py) | Builds the `sdk/python` wheel, installs it offline into a fresh virtualenv without `nika`, runs `python -m agent.runtime diagnosis` on `sdk/python/example`, and asserts `report.json` and `messages.jsonl` (`["agent_start", "agent_done"]`). |
| Architecture and API boundaries | [`tests/ci/test_authoring_boundaries.py`](../tests/ci/test_authoring_boundaries.py) | Enforces authoring/protocol isolation, one-way package layering, private `_` boundaries, dynamic-import allowlist, cold-import purity, `sdk/python/` zero-`nika`-import isolation, `< 1,000`-line source modularity, and `__all__` / version markers. See [Architecture](architecture.md#enforced-boundaries-and-gates). |
| 4-group parallel offline suite | [`ci.yml`](../.github/workflows/ci.yml) (`unit-contract`) | Runs `(unit or contract) and not live` across four disjoint parallel processes (`rendered`, `environments`, `core`, `other`), each with an isolated `NIKA_STATE_DIR` and pytest cache. |
| Conventional Commits | [`commit-messages.yml`](../.github/workflows/commit-messages.yml) and [`scripts/git-hooks/commit-msg`](../scripts/git-hooks/commit-msg) | Checks PR titles (rejecting trailing `(#<N>)`) and every PR commit subject, rejecting unsquashed `fixup!`, `squash!`, and `amend!` commits. |
| Required CI gate (`ci-ok`) | [`ci.yml`](../.github/workflows/ci.yml) | Requires every planned CI job to pass or be skipped; for PRs targeting `main`, also requires a passing Nightly on the head commit via [`.github/scripts/dev_nightly.py`](../.github/scripts/dev_nightly.py) (except `.github/`-only PRs). |

### Core type checks

The offline job fails on any Pyright `standard` error across `src/nika`, `sdk/python`, `scripts`, and the [listed host agent packages](../pyrightconfig.json). Include new host agent packages and all sources shipped in the [SDK wheel](../sdk/python/hatch_build.py). Check custom harnesses in their own sandbox. NOOA generates the body of `investigate` from its source at runtime, so keep its prompt and method declaration intact. Changes to `pyrightconfig.json` or `scripts/generate_p4_stubs.py` select the `unit-contract` job. Check the host-side NetComplete runner here; its Python 2.7 payload runs only in the pinned solver image and must pass the [routing completion tests](../tests/nika/validation/test_routing_completion.py) there.

Run the same type check locally from the repository root, regenerating P4 message stubs whenever the binding version changes without adding generated stubs to the runtime import path:

```sh
uv sync --group labs --group dev --group p4 --group typecheck --extra netlab --extra sade --extra sdk --extra batfish
PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python .venv/bin/python scripts/generate_p4_stubs.py
.venv/bin/pyright --pythonpath .venv/bin/python
```

### Offline CI partitioning

The [`unit-contract` job](../.github/workflows/ci.yml) must execute every test selected by `(unit or contract) and not live` exactly once. It partitions tests into four disjoint processes:

1. `rendered`: `tests/nika/net_env/test_rendered_configs.py` (offline config regeneration).
2. `environments`: `tests/nika/net_env` excluding `test_rendered_configs.py`.
3. `core`: `tests/nika` excluding `tests/nika/net_env`.
4. `other`: all remaining test directories outside `tests/nika` (acting as the default discovery group for new test directories).

Each process receives its own `NIKA_STATE_DIR` and pytest cache directory. The job waits for every process, prints all logs, and fails if any process exits nonzero. Install the netlab renderer and P4 bindings (`--group p4 --extra netlab`) so their contracts execute in CI. When repartitioning, compare the union of collected node IDs (including skips) against a single serial invocation, and confirm failure propagation across groups. The [planner tests](../tests/ci/test_plan.py) require a non-unit job for every test explicitly run outside the offline job.

## CI selection

The [planner](../tests/ci/plan.py) selects every locally buildable [image](../tests/ci/constants.py) for a full run on both architectures (`ubuntu-24.04` and ARM64). Changes to the engine test helper select the current engine matrix; changes to the [container tests](../tests/benchmark/test_engine_container_e2e.py) also select the published release check. Verify selection rules with [`tests/ci/test_plan.py`](../tests/ci/test_plan.py) without requiring Docker during classification.

When comparing working tasks with a PR base, treat the base revision’s `problem` and `problems` fields as `failure` and `failures`. A field rename alone must leave the limited PR checks available for changed tasks and backends. Compare all other fields, including injection parameters, and keep the current task schema strict.

Nightly partitions the failure suite by deployment on each architecture. Keep each selected node ID in exactly one shard per architecture, including the standalone enterprise checks. Compare the collected IDs and their order within each shard against the unfiltered suite. Keep Kubernetes and LLMD on separate runners. Require Containerlab and the pinned gNMIc version before starting a shard that needs them. A VRF probe may remove only an interface it created.

On `sands-lab/nika` branches `dev` and `main`, route the amd64 SR Linux ISP shard and [Release admission](../.github/workflows/release-admission.yml) `live-heavy` shards to the dedicated `nika-heavy-lab` runner. Provision at least 48 GiB of RAM so Containerlab's admission floor and large labs fit, and raise host inotify and neighbor-table sysctls (`fs.inotify.max_user_instances=64000`, `net.ipv4.neigh.default.gc_thresh3=32768`) to match [`scripts/install.sh`](../scripts/install.sh). Keep ARM64 and other Nightly refs on GitHub-hosted runners. An amd64 hosted runner can exhaust memory during these labs. Register the dedicated host with `--no-default-labels --labels nika-heavy-lab`. Preinstall Containerlab and the workflow’s pinned gNMIc version on the service path. The runner needs local Docker access and passwordless sudo for [lab commands](../docs/operations/installation.md#allow-passwordless-sudo-for-containerlab) and `modprobe`. Keep this host separate from review and audit runners, store no CLI credentials on it, and dispatch Nightly only on reviewed commits.

On the dedicated lab VM alone, provision the [namespace directory rule](../config/systemd/nika-heavy-lab.conf) as root at `/etc/tmpfiles.d/nika-heavy-lab.conf`. Run `systemd-tmpfiles --create /etc/tmpfiles.d/nika-heavy-lab.conf` before starting the runner to create `/run/netns` or correct an existing private directory. Nightly checks that the runner can read and traverse it before deploying a lab.

Nightly builds an engine from the tested commit and runs the lightest working task of every failure through it, selected by [`tests/ci/engine.py`](../tests/ci/engine.py). A failure that the catalog covers only at size `l` runs its smaller pool task, so it fits a hosted runner. Published tasks belong to their pinned engine, and the working catalog can rename their failures or change their ground truth, so never run them on the current engine. A manual [release verification](../.github/workflows/release-engine-verify.yml) runs every published task of a release on its pinned engine. Both reproduce the score on regrading. Prepare lab images through the selected engine's own preflight. For a release whose image supports single-task replay, run the same trial in process with the image's own frontend and compare task ID, injected causes, and scores. Check the current frontend's stage events and nested engine record only on its own output. Because the `0.1.0` image supports whole-split runs only, verify its individual tasks through the engine API.

For full verification, distribute each resource class and each (resource class, scenario) group across shards with counts differing by at most one. Preserve the published order within each shard. Check the union against the frozen task IDs, with no duplicates. Prepare the expected IDs once from the selected engine alongside its image. Each runner independently collects its tasks from the engine, executes one trial at a time and checks its JUnit report against the prepared IDs. The fixed topology and SDN checks each run once across the matrix. When the release includes the original topology task, check device names in that trial instead of deploying it again.

Allow time for teardown and uploading results within the shard budget. Interrupt pytest before the job deadline and keep its nonzero exit status. Report missing, unexpected and unsuccessful tasks even after a failed test step. A missing or unreadable JUnit report fails verification.

Unit and contract tests must keep session files, the session index, and progress reports outside the host runtime. Use the [shared fixture](../tests/conftest.py) for in-process state, and pass a private absolute `NIKA_STATE_DIR` to subprocesses that open state. A stale trial with a matching ID must never delete another run's files or index entry.

PR and nightly failure checks share the [case catalog](../tests/support/failure_catalog.py) and [runner](../tests/support/failure_e2e.py). Preserve case order, IDs, inject seeds, and selected stages. Retry startup once only for Kubernetes labs, closing any registered session before retrying. A failed cleanup, interrupted run, or failed incident must propagate without retry.

## Consolidation

1. Find the existing owner of the guarantee before adding a test. Check related fields from one operation together. Use named parameters when inputs exercise distinct boundaries, and keep cases independent when failure modes, setup, or lifetimes differ.
2. A replacement must retain every distinct input class, expected value, rejection, side effect, supported deployment profile, and cleanup assertion. Record where each removed guarantee is exercised; lower test counts or line counts alone prove nothing about coverage.
3. Share expensive read-only inputs only when the cache key includes every option that affects them. Never share mutable environments, session state, credentials, or trial outputs across independent cases. Re-run affected tests both in isolation and within their suite.
4. Keep the same tier, prerequisite checks, behavior-exercising timeouts, and CI selection. Do not replace a real process, network, or protocol with a mock when the guarantee depends on it. Compare timing improvements on the same selection under the same conditions.

Collect ISP scenarios by directory name, parse candidate files only for selected scenarios, and exercise every deployment from the pool and current release in a fresh environment. Report profile options on failure and continue checking the remaining profiles.

## Acceptance by change

| Change | Required evidence |
| --- | --- |
| Agent or SDK | The harness receives only the permitted prompt, tools, workspace, and budget. Verify report freezing, mapper agreement, and denial of diagnosis tools during submission. See [Agent integration](agent-integration.md). |
| Engine, scheduling, or scoring | Preserve the recorded engine, task identity, visible incident, grade, and resume behavior across completed, failed, and interrupted trials. See [Benchmark release contracts](benchmark-contracts.md). |
| Scenario, failure, telemetry, or workload | Verify healthy and injected states in a real session, observe the symptom through an allowed tool, and check restoration where promised. Close only owned sessions even on failure. See [Scenario validation](scenario-validation.md) and [Fault lifecycle](fault-lifecycle.md). |
| Catalog or generated reference | Compare against the authoritative registry or release. Reject missing or duplicate rows, stale links, and unintended changes to release data. |
| CI selection | Test affected and unaffected paths with [`tests/ci/test_plan.py`](../tests/ci/test_plan.py); a shared fixture change can affect every tier. |

Preview the [planner](../tests/ci/plan.py) output before changing path-to-job rules or [`ci.yml`](../.github/workflows/ci.yml). CI failure checks can select a representative deployment, whereas a change to a published task also requires evidence from that exact task with its workload and settings. The mock agent reads ground truth and verifies plumbing only.
