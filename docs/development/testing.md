# Test a change

Run the offline suite from the repository root. It works without Docker. Append a test path to check one component.

```shell
uv run pytest -q -rs -m '(unit or contract) and not live'
```

Check the skip summary. To include the netlab, P4 and agent SDK checks that CI runs, use

```bash
PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python uv run --group p4 --extra netlab --extra sade --extra sdk pytest -q -rs -m '(unit or contract) and not live'
```

If you changed network behavior, also run the affected task on Docker and check what the agent can observe.

## Choose a test

| Change | Start here |
| --- | --- |
| Agent or harness | [Agent tests](#agent-tests) |
| Submission or scoring | `uv run pytest -q tests/benchmark/test_score_reply.py tests/nika/evaluator` |
| Task definition or release | [Run that task](#test-a-changed-task-as-written) · [Verify its engine](#verify-benchmark-engines) |
| Environment or failure | [Check startup and injection](#run-ci-tests-locally) |
| Test selection | `uv run python -m tests.ci.plan --base origin/dev` |

Use `-m integration` for real services or backends and `-m e2e` for complete workflows. Add `and not live` to exclude tests that use external services. Live tests may incur charges or publish results. Read the [test contracts](../../specs/testing.md) before adding or merging tests.

## Environment prerequisites

Start from the Linux host setup in [Installation](../operations/installation.md). Some environments need more than Docker, for CI tests and for task runs alike:

- `enterprise_branch`: a host that supports WireGuard and lets the test create a Linux VRF device, with the `ip` command and `sudo` (passwordless if you cannot create VRF devices directly). If the VRF device cannot be created, pytest skips the test; see [Host kernel lacks the vrf module](../operations/troubleshooting.md#host-kernel-lacks-the-vrf-module-enterprise_branch) to fix it.
- Containerlab environments such as `min3clos`:
  - Shared host setup: `clab` on `PATH` and permission to deploy with it (open a new login shell after the installer adds you to `clab_admins`), and [passwordless `sudo` for the host commands NIKA runs](../operations/installation.md#allow-passwordless-sudo-for-containerlab).
  - Task runs: `gnmic` for Nokia SR Linux devices, the default, or for telemetry. SONiC devices on an arm64 host also need amd64 emulation; see [SONiC routers on Containerlab](../operations/scenarios/isp-wan-vendor.md#sonic-routers-on-containerlab).
  - Local CI tests that deploy Containerlab on the host, such as the failure check and the Containerlab pipeline: `gnmic` always; pytest skips the test if `clab` or `gnmic` is missing. The benchmark-engine test needs neither, because the engine image supplies them.
- Kubernetes environments: a Docker daemon that allows privileged containers, enough free space on the Docker filesystem that Kubernetes does not evict pods during the run (Nightly's Kubernetes startup job requires at least 30 GiB free before pytest), and raised [host inotify limits](../operations/troubleshooting.md#host-inotify-limits-too-low-k3s--xrd). Pytest checks Docker access only; without privileged-container support, disk space, or inotify capacity, startup can still fail.
- Licensed router profiles: Cisco IOS XR (XRd) needs the raised [host inotify limits](../operations/troubleshooting.md#host-inotify-limits-too-low-k3s--xrd) and its image, as described in [Native IOS XR routers](../operations/scenarios/isp-wan-vendor.md#native-ios-xr-routers); RouterOS needs `/dev/kvm` access and its image, as described in [Install the RouterOS image](../operations/scenarios/isp-wan-vendor.md#install-the-routeros-image).

## Run CI tests locally

Add `--require-docker` to the pytest commands below to fail if Docker is unavailable, as CI does. Set CI variables for one command at a time. Pytest also reads `.env`, so remove stale `NIKA_CI_*` values from it.

```shell
# One image on the host arch
NIKA_CI_IMAGE=nika/frr uv run pytest tests/ci/test_images.py -q -rs

# One scenario light startup
NIKA_CI_SCENARIO=campus_lan uv run pytest tests/ci/test_scenario_startup.py -q -rs

# The check the planner picks for one failure, at full verification depth
env -u NIKA_CI_FAILURE_CASE NIKA_CI_VERIFY_DEPTH=full NIKA_CI_FAILURE=bgp_acl_block \
  uv run pytest tests/ci/test_failure_case.py -q -rs
```

## Rerun a CI failure check

On an amd64 host at the tested commit, save the job’s `NIKA_CI_FAILURE_CASE` value as `case.json`. Use full verification to include symptoms and recovery.

```shell
NIKA_CI_VERIFY_DEPTH=full NIKA_CI_FAILURE_CASE="$(cat case.json)" \
  uv run pytest tests/ci/test_failure_case.py -q -rs
```

## Test a changed task as written

A CI failure check may choose a different deployment. To run the exact task, set `TASKS` to your file and list its IDs.

```shell
TASKS=benchmark/working/cases.yaml
uv run nika benchmark list --config "$TASKS"
```

Set `TASK_ID` to an ID from the list, then run it into a new results directory, so NIKA does not resume an earlier trial:

```shell
RUN_DIR="results/check-$TASK_ID-$(date +%s)"
uv run nika benchmark run --config "$TASKS" --task-id "$TASK_ID" --agent oracle --result_dir "$RUN_DIR"
uv run nika inspect --result-dir "$RUN_DIR"
```

Confirm the benchmark plan when prompted; declining exits without running a trial.

The command can exit successfully even when the oracle does not solve the task. Open the URL that `nika inspect` prints and select the trial's Scores tab. Check that `detection_score` under Detection is 1.0 and, for a task with a failure, that `f1` under RCA is 1.0. If not, check the trial's `oracle.json` for failed evidence (see [Oracle solver](../benchmarks/oracle-solver.md)). If the evidence passed but the score is low or missing, or the trial has no `oracle.json`, the submission and the trial logs show where the run went wrong.

## Verify benchmark engines

Run one task through your frontend and the engine pinned in the release manifest. Set `NIKA_CI_ENGINE_COMPARE=1` to repeat the task in process with the frontend and engine bundled in that same image.

```shell
NIKA_CI_ENGINE_RELEASE=0.2.0 NIKA_CI_ENGINE_SPLIT=dev \
NIKA_CI_ENGINE_TASK_ID=dc_clos__dns_service_down__s__hd9aff9b74462 \
NIKA_CI_ENGINE_COMPARE=1 \
  uv run pytest tests/benchmark/test_engine_container_e2e.py::test_pinned_release_runs_on_engine_container -q -ra
```

To verify every task of a release on its pinned engine, start [Release engine verification](../../.github/workflows/release-engine-verify.yml) manually. [Nightly](../../.github/workflows/nightly.yml) uses the same workflow to run one working task per failure on an engine built from the tested commit. Use a separate Docker daemon for each pinned engine version.

## Agent tests

Test the harness and report mapping offline.

```shell
uv run pytest -q tests/agent/test_external_agents.py tests/agent/test_runtime_schemas.py tests/nika/evaluator/test_report_mapper.py
```

For sandbox tests, first [set up the runtime](../operations/agent-sandbox.md#set-up-the-runtime). Run sandbox checks serially. To test a live model, configure the [provider credentials](../agents/agent-implementations.md) and select the matching test.

```shell
uv run pytest -q -rs tests/agent/test_sandbox_security.py tests/agent/test_sandbox_isolation.py
uv run pytest -q -rs tests/agent/test_sandbox_agents.py -k Codex
```

The test-only `mock` agent reads ground truth. Use it to exercise a workflow without inference charges. Use [Oracle](../benchmarks/oracle-solver.md) to check whether a task has observable evidence.

## Run leaderboard submission audits

Follow the [submission guide](../benchmarks/leaderboard-submission.md) to validate a package. Maintainers can check the [audit job and runner setup](../../specs/review-runners.md#run-leaderboard-submission-audits).

## Check Nightly before merging into main

For a pull request targeting `main`, `ci-ok` requires the latest completed [Nightly](../../.github/workflows/nightly.yml) on the exact head commit to pass. Changes confined to `.github/` are exempt. A run cancelled before any job failed does not count.

If the check reports no matching run, start Nightly on the branch that points to the head commit. You need write access to the repository. For a fork, ask a maintainer to publish the same commit on a repository branch.

```shell
gh workflow run nightly.yml --repo sands-lab/nika --ref <branch>
```

In Actions, open **Nightly · dev** to see the test results for `dev`. [Report dev CI failures](../../.github/workflows/dev-nightly-status.yml) retries failed jobs once and tracks remaining failures in an issue. Its summary links to the latest completed Nightly and CI runs. Check each result there, even when the reporting workflow is green.

When Nightly passes on the same commit on `dev`, the reporting workflow retries `ci-ok` if Nightly was the only blocker. Fix and rerun other failed jobs. If the gate is still red after all required checks pass, rerun `ci-ok`.
