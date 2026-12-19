# Testing guide

This guide is for contributors who need to choose and run the smallest relevant NIKA test suite. [Layout](#layout) maps each suite under [`tests/`](../../tests/) to the code it tests. To run CI tests on your machine or replay a failed CI check, see [Run CI tests locally](#run-ci-tests-locally) and [Rerun a CI failure check](#rerun-a-ci-failure-check).

## Layout

| Directory | Maps to | Purpose |
|-----------|---------|---------|
| `tests/agent/` | `src/agent/` | Per-agent unit tests and sandbox E2E |
| `tests/benchmark/` | `benchmark/` + workflow run/resume | Batch, release, trials, sandbox benchmark runs; runner YAML load contracts |
| `tests/compat/` | `src/nika/net_env/compat/` + `src/nika/problems/compat/` + `benchmark/releases/` | Published releases keep their task failures, ground truth, and fault ontology |
| `tests/leaderboard/` | `src/nika/workflows/leaderboard/` + CLI | Pack/validate/submit unit tests; mocked release→submit E2E; opt-in live GitHub PR (`NIKA_LEADERBOARD_E2E=1`) |
| `tests/ci/` | GitHub Actions CI | Job planner, image builds, light startups, [failure checks](../../GLOSSARY.md#runs), mock-agent pipeline, installed benchmark |
| `tests/nika/cli/` | `src/nika/cli/` | CLI smoke and import wiring |
| `tests/nika/workflows/integration/` | end-to-end session pipeline | env → inject → mock agent → close → metrics → summary |
| `tests/nika/problems/` | `src/nika/problems/` | Failure injection smoke tests (Kathara + Containerlab) |
| `tests/nika/net_env/` | `src/nika/net_env/` | Network environment deploy and topology checks |
| `tests/nika/service/` | `src/nika/service/` | Service-layer unit and live API smoke tests |
| `tests/nika/runtime/` | `src/nika/runtime/` | Runtime/backend unit tests and session index |
| `tests/nika/evaluator/` | `src/nika/evaluator/` | Rule-based scoring unit tests |
| `tests/nika/metrics/` | `src/nika/metrics/` | Exporter attribution of sessions and benchmark runs; dashboard series |
| `tests/support/` | Not applicable | Shared bases, prerequisites, and pipeline helpers |

Local lab integration tests need the `labs` dependency group, which `uv sync` installs by default.

Packet capture inspect tests and live inspect operations require `tshark` on lab nodes (`nika/base` and `nika/frr` images). Rebuild those images after Dockerfile changes. Capture uses `tcpdump` or `dumpcap` when present on the node.

## Pytest markers

Markers are registered in `pyproject.toml`. Each test declares exactly one execution tier: `unit`, `contract`, `integration`, or `e2e`. Collection fails when a test has no tier or multiple tiers. `sandbox`, `live`, `ci_smoke`, and `nightly` add run requirements or scheduling information.

| Marker | Purpose |
|--------|---------|
| `unit` | Isolated logic without Docker or external services |
| `contract` | Offline registry, benchmark YAML, schema, and artifact contracts |
| `integration` | Real backend or service interaction without a complete workflow |
| `e2e` | Complete user, benchmark, scenario, or failure workflow |
| `sandbox` | Agent sandbox (sbx or E2B) isolation and security |
| `live` | Real LLM, GitHub, or Batfish service |
| `ci_smoke` | Docker-backed tests that GitHub Actions CI jobs run (`tests/ci/`) |
| `nightly` | Heavy suites for scheduled runners |

Before running Docker-backed tests, prepare the host as described in [Environment prerequisites](#environment-prerequisites); some tests skip when a prerequisite is missing, so check the skip reasons that `-rs` prints before treating a suite as fully exercised.

```shell
# Fast local smoke (no Docker)
uv run pytest -m "(unit or contract) and not live" -q

# Tests marked ci_smoke on this host (Docker with BuildKit); see "Run CI tests locally" for single CI jobs
uv run pytest -m ci_smoke -q -rs

# Emulator / lab integration (Docker / containerlab)
uv run pytest -m integration -q -rs

# Complete workflows that do not need live credentials
uv run pytest -m "e2e and not live" -q -rs

# Sandbox isolation (serial; sbx or an E2B service, plus Docker)
uv run pytest -m sandbox -q

# Real LLM / live services (credentials required)
uv run pytest -m live -q
```

## GitHub Actions

Workflows live under [`.github/workflows/`](../../.github/workflows/):

| Workflow | When | Runners | What |
|----------|------|---------|------|
| [`ci.yml`](../../.github/workflows/ci.yml) | PR, push to `main`, daily on `dev`, manual | `ubuntu-24.04`; `ubuntu-24.04-arm` as described below | `unit`+`contract` (including the published release preflight); `nika/*` images; Kathará light startups; one-shot install through user CLI benchmark completion; `dc_clos` and Containerlab `min3clos` mock-agent pipelines; engine oracle jobs covering Kathará, Containerlab, P4, and SDN; available published-engine checks; [failure checks](../../GLOSSARY.md#runs) |
| [`nightly.yml`](../../.github/workflows/nightly.yml) | daily on `main` and on `dev`, manual | dual-arch startup/artifact suites; amd64 benchmark shards; `nika-heavy-lab` for the `baseline-srlinux` failure artifact shard | All dev and test tasks from the latest benchmark release through the current engine and in process. Existing startup/artifact suites remain. |

A pull request runs only the jobs its changed paths need. The `changes` job runs the planner, [`tests/ci/plan.py`](../../tests/ci/plan.py), which holds the path-to-job mapping, and writes the selected jobs, architectures, and failure checks to the run summary. To preview the selection locally, fetch your pull request's target branch and pass it:

```shell
uv run python -m tests.ci.plan --base origin/dev
```

The preview includes your uncommitted and untracked changes; the Actions run summary shows what CI selected.

A [failure check](../../GLOSSARY.md#runs) runs without an agent. To reproduce a failing check from a CI run, see [Rerun a CI failure check](#rerun-a-ci-failure-check); to run a changed task with an agent and its own settings, see [Test a changed task as written](#test-a-changed-task-as-written).

### Environment prerequisites

Start from the Linux host setup in [Installation](../operations/installation.md). Some environments need more than Docker, for CI tests and for task runs alike:

- `enterprise_branch`: a host that supports WireGuard and lets the test create a Linux VRF device, with the `ip` command and `sudo` (passwordless if you cannot create VRF devices directly). If the VRF device cannot be created, pytest skips the test; see [Host kernel lacks the vrf module](../operations/troubleshooting.md#host-kernel-lacks-the-vrf-module-enterprise_branch) to fix it.
- Containerlab environments such as `min3clos`:
  - Shared host setup: `clab` on `PATH` and permission to deploy with it (open a new login shell after the installer adds you to `clab_admins`), and [passwordless `sudo` for the host commands NIKA runs](../operations/installation.md#allow-passwordless-sudo-for-containerlab).
  - Task runs: `gnmic` for Nokia SR Linux devices, the default, or for telemetry. SONiC devices on an arm64 host also need amd64 emulation; see [SONiC routers on Containerlab](../operations/network-scenarios.md#sonic-routers-on-containerlab).
  - Local CI tests that deploy Containerlab on the host, such as the failure check and the Containerlab pipeline: `gnmic` always; pytest skips the test if `clab` or `gnmic` is missing. The benchmark-engine test needs neither, because the engine image supplies them.
- Kubernetes environments: a Docker daemon that allows privileged containers, enough free space on the Docker filesystem that Kubernetes does not evict pods during the run (Nightly's Kubernetes startup job requires at least 30 GiB free before pytest), and raised [host inotify limits](../operations/troubleshooting.md#host-inotify-limits-too-low-k3s--xrd). Pytest checks Docker access only; without privileged-container support, disk space, or inotify capacity, startup can still fail.
- Licensed router profiles: Cisco IOS XR (XRd) needs the raised [host inotify limits](../operations/troubleshooting.md#host-inotify-limits-too-low-k3s--xrd) and its image, as described in [Native IOS XR routers](../operations/network-scenarios.md#native-ios-xr-routers); RouterOS needs `/dev/kvm` access and its image, as described in [RouterOS simple BGP scenario](../operations/network-scenarios.md#routeros-simple-bgp-scenario).

### Run CI tests locally

Run the tests of one CI job locally. Pytest loads the checkout's `.env` without overriding variables you set, so keep `NIKA_CI_*` variables out of `.env`. Prepare the host first: these examples need Docker with BuildKit and the [environment prerequisites](#environment-prerequisites) of the environment they start, or pytest may skip them; `-rs` prints why pytest skipped a test. The failure example below runs the check the planner picks for `bgp_acl_block` when no task changed, so it can differ from the check in a pull request's run summary.

```shell
# One image on the host arch
NIKA_CI_IMAGE=nika/frr uv run pytest tests/ci/test_images.py -q -rs

# One scenario light startup
NIKA_CI_SCENARIO=campus_lan uv run pytest tests/ci/test_scenario_startup.py -q -rs

# The check the planner picks for one failure, at full verification depth
env -u NIKA_CI_FAILURE_CASE NIKA_CI_VERIFY_DEPTH=full NIKA_CI_FAILURE=bgp_acl_block \
  uv run pytest tests/ci/test_failure_case.py -q -rs
```

### Rerun a CI failure check

The host needs the [prerequisites](#environment-prerequisites) for the check's environment, and `uv` on `PATH`. If your original checkout's `.venv/bin` supplies `uv`, `clab`, or `gnmic`, prepend its absolute path to `PATH` before step 3. To rerun the exact check from a CI run:

1. In the failure job's log, copy the commit SHA from its checkout step and assign it to `SHA` in your local shell, and copy the `NIKA_CI_FAILURE_CASE` value from its "Inject, verify, check symptom, recover" step.
2. Create a clean worktree at that commit. For a pull request it is the test merge.

   ```shell
   REPO=https://github.com/sands-lab/nika.git  # the repository whose Actions run you are replaying
   git cat-file -e "$SHA^{commit}" 2>/dev/null || git fetch "$REPO" "$SHA"
   git worktree add ../nika-replay "$SHA" && cd ../nika-replay
   ```

   For a Containerlab check, first reuse `clab` and `gnmic` from the original checkout's `.venv/bin`. Only if the host lacks them, run `./scripts/install.sh --skip-images` in the new worktree. It still changes host settings, such as loading and persisting the `vrf` module and raising host limits, and it needs the host prerequisites in [Installation](../operations/installation.md), including the `vrf` kernel module. Then, in a new login shell if the installer changed your groups, activate the environment the installer created in the worktree (`source .venv/bin/activate` by default).

3. Save the copied value to a file, for example `case.json`. CI runs failure checks on amd64, so use an amd64 host to match it. Run it at full verification depth, because artifact depth skips the symptom and recovery checks:

   ```shell
   NIKA_CI_VERIFY_DEPTH=full NIKA_CI_FAILURE_CASE="$(cat case.json)" \
     uv run pytest tests/ci/test_failure_case.py -q -rs
   ```

If the commit is neither in your local repository nor on GitHub, you cannot replay the original check. Use a current CI run that contains the same check, if one exists; a new run may not plan it. For a representative check of the failure, run the failure-by-name example in [Run CI tests locally](#run-ci-tests-locally).

### Test a changed task as written

To run a changed task with its own settings, you need an agent (`--agent oracle` needs no model or [sandbox](../operations/agent-sandbox.md)), any licensed image the task uses, and the [environment prerequisites](#environment-prerequisites); see [Batch mode](../operations/cli-reference.md#batch-mode). A failure check cannot replace this run, because it tests one failure with the environment's business traffic and can use other settings; see [How the planner selects jobs](#how-the-planner-selects-jobs). Set `TASKS` to the task file, task matrix, or candidate file you changed, such as `benchmark/working/cases.yaml` or `benchmark/working/pool/dc_clos/healthy.yaml`, then list its task IDs.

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

---

### How the planner selects jobs

The local preview diffs your checkout against its merge base with the target branch, while Actions uses GitHub's pull request file list and compares changed task files in the test merge with the pull request's base commit. The two can therefore differ when the target branch has moved since you branched.

For example, a change only under `docs/` selects no test jobs, and a change to dependencies, `ci.yml`, or a source path the planner has no rule for selects every standard job. *Standard jobs* are the jobs and images that a full run selects.

Changed failure modules, changed failure tasks under `benchmark/working/` (pull requests only), shared failure code, and some environment changes request failure checks; [`tests/ci/plan.py`](../../tests/ci/plan.py) holds the full mapping, and the preview shows what your change requests. Most environment changes select light startups or mock-agent pipelines; some rules request a representative failure check instead, such as `link_flap` on `isp_abilene` for changes to ISP environment or topology source code, or on `k8s_lab` for shared Kubernetes code. The run summary shows what your change selected; test other affected environments locally.

To see what CI exercised for a changed task, find the failure jobs whose `NIKA_CI_FAILURE_CASE` value in the log has the task's failure ID as `problem`, and check each of them as described below. If there is none, CI did not check that failure, and the run summary may not say why; run the task as written. Open each job's "Inject, verify, check symptom, recover" step: a successful job can still contain a skipped test, so only a test that pytest reports as passed establishes coverage. If no matching test passed, replay a matching check as in [Rerun a CI failure check](#rerun-a-ci-failure-check) or run the task as written. A task with several failures gets one requested check per failure, and none of them uses the task's `inject` mapping.

If the test passed, the check injected the task's own failure settings only if all of these hold:

* `scenario` is the task's environment, and the check deploys the task's topology: any `-s` option in `env_run_args` equals the task's topology size, or the environment's default when the task sets none. An environment with a fixed topology, such as `min3clos`, takes no `-s` option, and its logged `topo_size` does not change the deployment.
* `env_run_args` holds `nika env run` options, such as `-s` for the topology size, `--backend`, `--device-profile`, or `--igp`; `uv run nika env run --help` lists them. Each option it sets equals the task's value, and each option it omits uses the environment's default in the task too.
* The check's final injection parameters equal the task's `inject` mapping, or for a task with several failures, its `inject.<problem>` entry. CI starts from `inject_params`, or generates parameters from `inject_seed` when that field is absent, and then applies `param_overrides`. The log does not record the result. Generated parameters depend on the code, so print them in a worktree at the CI run's commit, created as in [Rerun a CI failure check](#rerun-a-ci-failure-check), with the `NIKA_CI_FAILURE_CASE` value saved to `case.json`:

  ```shell
  uv run python -c "import json; from tests.ci.failure_cases import case_from_dict; from tests.support.failure_e2e import _resolve_params; print(_resolve_params(case_from_dict(json.load(open('case.json')))))"
  ```

If any of these does not hold, the log does not establish that CI used the task's settings; treat the check as representative. This includes every scheduled task, because CI does not read the injection parameters in its `schedule.events`. Even a full match shows only what the check exercised, not the task's traffic, schedule, or other settings. In every case, to verify the complete task, follow [Test a changed task as written](#test-a-changed-task-as-written). [`tests/ci/failure_cases.py`](../../tests/ci/failure_cases.py) defines how CI builds a check from a task.

The run summary lists the planned pairs, failures for which the planner found no eligible check (for example, those whose environments all need a licensed vendor image), and checks left out by the planner's limit. A planned job can still skip its test, for example when the runner cannot create Linux VRF devices; the job's pytest output shows whether the check ran.

| Event | Jobs | Architectures |
| --- | --- | --- |
| Pull request | Jobs selected by the planner | amd64; arm64 too when the pull request changes Kathará image build files, the installer, `.env.example`, dependencies, the Python version, `ci.yml`, or anything under `.github/actions/`; the planner preview shows the selection for your change |
| Push to `main` | Every standard job, including requested `link_down` failure checks on `dc_clos` and `min3clos`, plus checks the pushed changes select (a push that creates the branch has no changed paths and runs the standard jobs only) | amd64 and arm64 |
| Manual run | Every standard job, including those `link_down` failure checks | amd64 and arm64 |

Merges into `dev` start no CI run, because the pull request already ran its selected jobs. Instead, the daily Nightly run on `main` starts a manual CI run and a Nightly run on `dev`, each from `dev`'s own workflow file. The CI run uses the manual-run selection in the table above, so jobs that support arm64 also run there. Together with the Nightly suites, it checks the merged state of `dev` within a day, including interactions between merged pull requests. To check a merge sooner, start CI on `dev` yourself; this needs GitHub CLI authenticated with write access to the repository:

```shell
gh workflow run ci.yml --repo sands-lab/nika --ref dev
```

The runs that the scheduled Nightly starts on `dev` send no notification when they fail, because `github-actions[bot]` starts them. The [Dev Nightly status](../../.github/workflows/dev-nightly-status.yml) workflow reports failed Nightly and CI runs dispatched on `dev`, both the scheduled ones and those contributors start. When the first attempt of the latest run fails or times out, it tries to rerun the failed jobs once and reports the run only if the rerun also fails or cannot start, so a single flaky job raises no report. Other failures, such as a run cancelled after a job failed, are reported without a retry. A reported failure opens a `bug` issue, or updates the open one, listing the failed jobs with links, the `dev` commit, and whether each job also failed in the previous run. The workflow comments on the issue when a workflow fails again or passes, and closes the issue once the latest Nightly and CI runs on `dev` both pass. Watch the repository's issues to receive these reports.

When `dev` lacks commits from `main`, the [Sync main into dev](../../.github/workflows/sync-main-to-dev.yml) workflow opens or updates a pull request from `main` into `dev` after each push to `main`. That pull request selects no CI jobs and no documentation review, because the push to `main` starts its own full CI run and eligible documentation changes were reviewed on the pull requests that brought them into `main`; check that push's CI run on `main` for the result.

Unit and contract tests, failure checks, published-engine checks, and the SDN engine run on amd64 only. For why the SDN engine stays on amd64, see the [maintainer decision](https://github.com/sands-lab/nika/issues/309#issuecomment-6624618475). A pull request that changes dependencies, `ci.yml`, or another path that selects every standard job also requests these `link_down` checks; changed tasks come first under the planner's check limit, so the run summary shows which were scheduled.

`ci-ok` passes when every job passed or was skipped; make it the required check instead of individual jobs. Light startup deploys each environment at size `s` and waits for startup verification at the configured `nika.runtime_validation.depth`, which defaults to `light`. Failure checks and light startups use published pool environments, not test-only fixtures.

For a pull request into `main`, `ci-ok` also requires that the latest finished Nightly on the pull request's head commit passed, so `dev` reaches `main` only in a state that Nightly has checked. A Nightly cancelled before any job failed does not count. Pull requests that change only `.github/` are exempt, so a broken workflow on `main` can be fixed there without the Nightly it breaks. The `ci-ok` run summary names the Nightly run it used, a matching run that is still in progress, or the command to start one.

To start Nightly, you need write access to `sands-lab/nika` and a branch in that repository that points at the head commit; for a pull request from `dev`, that branch is `dev`:

```shell
gh workflow run nightly.yml --repo sands-lab/nika --ref <branch>
```

For a pull request from a fork, a maintainer can push the same commit to a branch in `sands-lab/nika` and start Nightly there after reviewing it, because Nightly runs it on a [self-hosted runner](#maintain-self-hosted-runners).

When `ci-ok` failed only at the Nightly requirement, the Dev Nightly status workflow reruns it once the latest Nightly on `dev` passes on the same commit. Fix and rerun any other failed CI jobs yourself. If `ci-ok` is still failed after a Nightly passed on the head commit and the other CI jobs passed or were skipped, rerun the failed `ci-ok` job yourself.

### Maintain self-hosted runners

Documentation review, submission review, and heavy-lab workflows (Nightly SR Linux jobs and Release admission) use separate GitHub Actions runner registrations. The review and audit instances can share a host with enough CPU, memory, and disk space; `heavy-lab` needs its own host, as described below. Each registration accepts one job at a time; simultaneous jobs use separate working directories.

| Instance | Repository | Routing label |
| --- | --- | --- |
| `docs-review` | `sands-lab/nika` | `nika-docs-fallback` |
| `nika-audit` | `sands-lab/nika` | `nika-audit` |
| `leaderboard-audit` | `sands-lab/nika-leaderboard` | `nika-audit` |
| `heavy-lab` | `sands-lab/nika` | `nika-heavy-lab` |

The `heavy-lab` instance runs the Nightly `baseline-srlinux` and SR Linux ISP integration jobs as well as [Release admission](../../.github/workflows/release-admission.yml). Give the host at least 48 GiB of memory so Containerlab's 32 GiB admission floor and Kubernetes environments fit, and raise host inotify and neighbor-table limits to match [`scripts/install.sh`](../../scripts/install.sh) (`fs.inotify.max_user_instances=64000`, `net.ipv4.neigh.default.gc_thresh3=32768`).

The `heavy-lab` runner user needs:

- access to the Docker daemon on the same Linux host, because NIKA runs `ip`, `tc`, and `nsenter` on that host;
- `clab` on the service's `PATH`, with permission to deploy;
- `gnmic` at the version set by `GNMIC_VERSION` in [`nightly.yml`](../../.github/workflows/nightly.yml), on the service's `PATH`;
- [passwordless `sudo` for the host commands NIKA runs](../operations/installation.md#allow-passwordless-sudo-for-containerlab), and for `modprobe`.

With those binaries preinstalled, Nightly skips the Containerlab and gnmic installers, which would otherwise write to `/usr/local/bin` with `sudo`.

A `heavy-lab` job runs the code of the branch that started Nightly with Docker access and passwordless `sudo`, so it can read everything on its host, including other runner instances' CLI logins. Register `heavy-lab` on a host that holds no reviewer, audit, or GitHub CLI logins, and start Nightly only on commits you have reviewed.

The documentation fallback needs Python 3.10 or later and at least one reviewer CLI logged in with a subscription for the runner user. It tries Codex CLI, then Claude Code (`claude`), then Antigravity CLI (`agy`), and moves to the next when the current one is not installed or reports exhausted quota or credits. Any other reviewer failure fails the review. If you install Codex, run `codex --no-daemon exec --help` to check its support and update Codex if it rejects the option, and on Linux install the [Codex sandbox prerequisites](https://developers.openai.com/codex/concepts/sandboxing#prerequisites), including `bubblewrap`.

Choose a runner user and a runner root on the host's local disk that the user owns, for example `/srv/nika`. Keep the root off network-mounted home directories: runner work directories, tool caches, and reviewer CLI state grow with every job. The service sets the user's `HOME` to `<root>/home`. On a host with review or audit instances, log the CLIs those instances need in with that `HOME`; on the `heavy-lab` host, log nothing in, and start Nightly from another machine.

Configure each runner in `<root>/github-runners/<instance>` using GitHub's runner registration instructions. Audit and `heavy-lab` registrations use `--no-default-labels` with their routing label so ordinary self-hosted jobs cannot select them. Keep registration credentials outside the repository. Install Git, Python 3, `uv`, and GitHub CLI for the runner user. Audit runners also need Codex CLI; run `codex login status` to check model access, and authenticate GitHub CLI for audit proposal publication. The documentation runner needs the reviewer CLIs described above. Both audit registrations need the auditor's dependencies; the workflow installs its selected NIKA checkout. Model access and repository secrets remain separate from runner registration.

If a reviewer CLI, `clab`, or `gnmic` is installed outside `<root>/home/.local/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, and `/sbin`, set a complete `PATH` line in `<root>/github-runner.env`, such as `PATH=/opt/codex/bin:/srv/nika/home/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` with your runner root; it replaces the template's `PATH`. Keep `/usr/sbin` and `/sbin` on `PATH` so `heavy-lab` finds `ip` and `tc`. To change it later, restart each instance after its current job finishes.

Install the shared [systemd service template](../../config/systemd/nika-github-runner@.service) for all instances on the host. It runs as a system service, so the runners start at boot without a login session. Run this block from a NIKA checkout on the runner host:

```shell
RUNNER_USER=nika-runner  # the account you chose
RUNNER_ROOT=/srv/nika    # a local-disk directory that account owns
INSTANCE=heavy-lab       # an instance registered on this host
unit_dir=$(mktemp -d) &&
  sed -e "s|@RUNNER_USER@|$RUNNER_USER|g" -e "s|@RUNNER_ROOT@|$RUNNER_ROOT|g" \
    config/systemd/nika-github-runner@.service > "$unit_dir/nika-github-runner@.service" &&
  sudo install -m 644 "$unit_dir/nika-github-runner@.service" /etc/systemd/system/ &&
  sudo systemctl daemon-reload &&
  sudo systemctl enable --now "nika-github-runner@$INSTANCE.service"
rm -rf "$unit_dir"
```

For each other instance registered on that host, run `sudo systemctl enable --now nika-github-runner@<instance>.service`.

The shared template sets `UMask=0077` to protect reviewer CLI credentials on audit hosts. On a dedicated `heavy-lab` host (which holds no credentials), override `UMask` and `Nice` with a systemd drop-in so generated Kathará container files remain readable by non-root daemons such as FRR and nginx:

```shell
sudo install -d /etc/systemd/system/nika-github-runner@heavy-lab.service.d
printf '[Service]\nNice=0\nUMask=0022\n' | sudo tee /etc/systemd/system/nika-github-runner@heavy-lab.service.d/heavy-lab.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart nika-github-runner@heavy-lab.service
```

After registering `heavy-lab`, start Nightly with the `gh workflow run` command in [How the planner selects jobs](#how-the-planner-selects-jobs) on a reviewed branch that contains the `baseline-srlinux` shard, such as `dev`, and confirm that the pytest summary of `failure artifact e2e baseline-srlinux (nika-heavy-lab)` reports every selected test as passed. Tests skip when a prerequisite is unavailable, and a job with skipped tests still succeeds.

Inspect an instance with `systemctl status nika-github-runner@<instance>` and `journalctl -u nika-github-runner@<instance>`. Before moving a registration, wait for its current job to finish and stop its service. Verify the replacement with a real workflow before removing the old registration and service. A repository-scoped runner accepts jobs only from its registered repository, including jobs in a reusable workflow called by that repository.

### Run leaderboard submission audits

Leaderboard CI calls the shared [submission audit workflow](../../.github/workflows/submission-audit.yml) from `dev` and defaults to its latest merged auditor and knowledge base. Both stages use the same checkout version within a run. Later runs include newly merged knowledge without a manual commit update. Local `submit` and `validate` use the deterministic checks installed with NIKA.

The `nika-audit` runner validates paired scores and trajectories, then reviews the same trajectory revision with its Codex login and `gpt-6-luna`. Shell tools are disabled for the model. The review stores candidate rules in a copy of the knowledge base, replays them against the trajectories, and uploads them with the review evidence.

The shared workflow defaults `publish_proposals` to `false`. A trusted manual dispatch with that input enabled opens deduplicated issues and a draft knowledge PR after a successful review. Verify the cited steps and rule scope before merging the knowledge PR.

To diagnose a failed review, inspect `review/scan-calls.jsonl` in its evidence artifact. It preserves completed trial-sample attempts and failed replies; `review/scan.jsonl` contains the current result for each sample. Failed CLI samples receive one failed-only retry when retries are enabled. Remaining errors or unsupported source checks keep proposal publication blocked. CI runs up to eight model calls concurrently, limited by the runner's CPU count.

Configure the caller repository's `HF_TOKEN` secret for restricted trajectories. The leaderboard caller uses `pull_request_target` so fork scores can be read as data while PR-supplied tests run separately without audit credentials. Only the trusted NIKA checkout is executed. Runner authentication and service setup are described in [Maintain self-hosted runners](#maintain-self-hosted-runners).

### Read the documentation check on a PR

Branch protection requires the GitHub Actions check `Check if docs passed` on `dev` and `main`. For a ready-for-review PR into either branch that changes a surviving `README.md` or a file under `docs/`, the check requires a passing report on the selected revision. Read the blocking and optional findings in the PR comment. Hosted Letta reviews first. A FAIL in the published report blocks the PR. If the hosted job hands off without a valid report, the self-hosted fallback reviews the same revision, and the PR comment names the reviewer that produced the report. With no surviving documentation changes, the check passes after `Select docs` resolves the test merge.

When the PR already has a review comment, the self-hosted fallback reviewer receives it and the changes since that review. For either reviewer's report, the workflow then adjusts severities: in files both reviews covered, a blocking finding on text unchanged since the previous review is reported as optional, unless the previous review blocked the same place. Findings on changed text keep their severity. A new review can still drop an earlier blocking finding that it judges resolved. If the previously reviewed commit is no longer available, the review runs without this adjustment.

Open the `Check if docs passed` job summary for the report used by that run. If fallback commit verification fails before the report reaches the check, read the fallback job summary for the findings. When the fallback reviewed the PR, the run’s `docs-review-<PR number>` artifact records the reviewed test merge in `reviewed_commit` and the reviewer in `reviewer`.

For a fork PR with documentation changes, the check fails and both reviewers are skipped until a maintainer reads the changes and applies the approval label. After a push or reopen, read the current changes and approve the new head. For a retry, use the workflow run that started when the maintainer added the label to that head. To start a fresh approval run when the label is still present, remove it and add it again. Fork reviews use the default branch's workflow and require the repository's Actions settings to allow `pull_request_target`.

```shell
gh pr edit <number> --add-label run-docs-review
```

* **No run or no target:** If `Select docs` failed, follow the recovery instruction in its log. For a same-repository PR with no run, resolve any conflicts shown in the merge box. Changing the target branch alone does not trigger a review. Push a new commit to trigger a run on the new target, including for forks without documentation changes. For a fork with documentation changes, a maintainer can instead renew approval for the current head.
* **Failed check:** Read the failed job’s log, even if the report passed. If a reviewer's error is unclear, ask the runner maintainer to inspect the transcript at the path in the log.
* **Queued fallback:** Ask the maintainer to confirm that a runner labeled `nika-docs-fallback` is online and available.
* **Outdated review:** Use the new run after a push. If only the test merge changed, a maintainer can choose **Re-run all jobs** to refresh the review. A rerun reports its result on the commit of the original run, so if the PR head has moved, push a new commit to a same-repository PR or renew approval for the current fork head to start a run on it.

#### Review documentation before pushing

From the repository root, run the same reviewer as the CI fallback on your committed branch. Use Git 2.38 or later with your commit identity configured, Python 3.10 or later, and at least one of the [reviewer CLIs listed under runner setup](#maintain-self-hosted-runners), logged in. To use Codex on Linux, also install the [Codex sandbox prerequisites listed under runner setup](#maintain-self-hosted-runners).

Fetch the PR's target branch from the receiving repository. For example, to review against this repository’s `dev` branch:

```shell
git fetch https://github.com/sands-lab/nika.git dev && python3 scripts/review_docs.py local FETCH_HEAD
```

For other targets, substitute the receiving repository and branch in the fetch command. The reviewer computes a test merge from committed HEAD and the fetched base and reviews it in a temporary checkout. Local and CI fallback reviews use the [NIKA documentation skill](../../.agents/skills/nika-docs/SKILL.md). Like the PR check, a local review starts from the branch's previous local report when one exists.

* **PASS or FAIL:** Read the JSON report at the printed path. A FAIL exits with a nonzero status. Fix blocking findings before rerunning.
* **A reviewer exited before producing a report:** Read the `.codex.log`, `.claude.log`, or `.agy.log` file beside the printed report path, correct the reported problem, and rerun the command.
* **Merge conflict:** Integrate the fetched base into your own branch, resolve and commit the conflicts, and retry.
* **No changed documentation:** The command exits successfully without running a reviewer.

## Verify benchmark engines

To check the frontend/engine boundary, run [`test_engine_container_e2e.py`](../../tests/benchmark/test_engine_container_e2e.py). It runs the oracle through the normal release workflow on tasks whose environment and failures the installed registry has, and the mock agent otherwise, such as on [release 0.1.0](../compat/release-0.1.0.md). The mock agent submits the expected answer, so its run checks submission and scoring; an oracle run also exercises the diagnosis. It checks each lifecycle stage (`start_trial`, `begin`, the agent behind the MCP gateway, `stop_trial`, and scoring), the outcome, ground truth, diagnosis score, tool-call errors, and fault presence. Every logged presence check must report `present`, or `not_applicable` for a healthy task. An engine that declares `presence_checks` must also record a `before_cleanup` check; on any other engine, a trial with a failure may instead have no checks and report its fault presence as `unverified` ([Fault presence](benchmark-contracts.md#fault-presence)). It also checks engine provenance and verifies removal of the session's owned containers and runtime resources. A passing process exit code alone is insufficient.

When the planner selects engine runtimes, PR CI builds the engine from the tested commit and runs those runtimes; pushes run all of them. Separately, when the planner selects the published-engine checks, CI runs one task from the Test split of each release whose manifest pins an engine, on that pinned engine, and skips deprecated releases, which NIKA refuses to run. The test lists the split's tasks from the engine and runs the first light-lab task with a failure, by task ID, so the check also covers a release whose environments this checkout no longer has. The pin can name a commit, so CI checks a release before it is tagged; discovery fails when the pinned commit is not in the clone.

Nightly selects the latest benchmark release by version and runs every task in its dev and test splits. It builds the current engine once and reuses the release verification workflow. Eight amd64 shards run on at most eight separate runners, with one trial at a time per runner. Nightly compares each engine trial with an in-process oracle trial. The other Nightly suites retain artifact verification depth; neither suite asserts failure recovery.

Run one task against the release manifest's actual engine locally:

```shell
NIKA_CI_ENGINE_PINNED=1 \
  uv run pytest tests/benchmark/test_engine_container_e2e.py -q -ra
```

The test defaults to one `dc_clos` task from release 0.2.0's test split. Set `NIKA_CI_ENGINE_RELEASE`, `NIKA_CI_ENGINE_SPLIT`, and `NIKA_CI_ENGINE_TASK_ID` to select another task. `NIKA_CI_ENGINE_TASK_ID=light` selects the first light task with a failure in each requested split, and `all` selects every task in the requested splits. Without `NIKA_CI_ENGINE_PINNED=1`, the test prepares a release using the current commit's engine. Set `NIKA_CI_ENGINE_COMPARE=1` to run the same task in process and compare scores. For release 0.1.0, set `NIKA_CI_ENGINE_PINNED=1` and leave compare mode off: this checkout has neither 0.1.0's environments nor an in-process engine for it.

To reproduce a published-engine job, check out the commit from the job's checkout step, as in [Rerun a CI failure check](#rerun-a-ci-failure-check), so the frontend and the manifest's engine pin match the job. Make sure the manifest's engine reference resolves in that checkout by fetching it from the repository that hosts it. A tag pin needs the tag, and a commit pin, used before a release is tagged, needs its maintenance branch:

```shell
git fetch https://github.com/sands-lab/nika.git tag v<version>      # tag pin
git fetch https://github.com/sands-lab/nika.git release/0.2.0      # commit pin
```

Then set the release to the version in the job name:

```shell
NIKA_CI_ENGINE_RELEASE=0.2.0 NIKA_CI_ENGINE_PINNED=1 \
NIKA_CI_ENGINE_SPLIT=test NIKA_CI_ENGINE_TASK_ID=light \
  uv run pytest tests/benchmark/test_engine_container_e2e.py -q -ra
```

To check every task of release 0.1.0 in both splits on its pinned engine, the checkout needs the engine commit that 0.1.0 pins; a shallow or single-branch clone can lack it, so fetch it with `git fetch origin release/0.1.0` ([Run release 0.1.0](../compat/release-0.1.0.md)). Also load the WireGuard kernel module (`sudo modprobe wireguard`), which the release's VPN environment needs to start its tunnel:

```shell
NIKA_CI_ENGINE_RELEASE=0.1.0 NIKA_CI_ENGINE_PINNED=1 NIKA_CI_ENGINE_COMPARE=0 \
NIKA_CI_ENGINE_SPLIT=dev,test NIKA_CI_ENGINE_TASK_ID=all \
  uv run pytest "tests/benchmark/test_engine_container_e2e.py::test_pinned_release_runs_on_engine_container" -q -ra
```

For all tasks in both splits of a release this checkout can also run in process, such as 0.2.0, dispatch [Release engine verification](../../.github/workflows/release-engine-verify.yml) from the branch whose frontend you want to test. It always compares each engine trial with an in-process run, so it cannot verify 0.1.0:

```shell
gh workflow run release-engine-verify.yml --ref <branch> -f release=0.2.0
```

The manual workflow defaults to the latest benchmark release; set `release` to select a version. It resolves the manifest's pinned engine once and distributes it to eight shards, with at most eight runners in parallel. Each runner executes one trial at a time, compares the engine and in-process results, and uploads per-trial artifacts even on failure. It requires the WireGuard and VRF kernel modules and at least 30 GiB free on the Docker filesystem before deployment. A coverage gate requires exactly one passing result for each assigned task; missing, duplicate, skipped, failed, or unexpected results fail the workflow. Nightly uses the same gate. The scheduled workflow takes effect only on the default branch; dispatch Nightly on a PR branch to validate changes before then.

To reproduce one shard locally after preparing those prerequisites:

```shell
NIKA_CI_ENGINE_PINNED=1 NIKA_CI_ENGINE_COMPARE=1 \
NIKA_CI_ENGINE_SPLIT=dev,test NIKA_CI_ENGINE_TASK_ID=all \
NIKA_CI_ENGINE_SHARD_INDEX=0 NIKA_CI_ENGINE_SHARD_COUNT=8 \
  uv run pytest tests/benchmark/test_engine_container_e2e.py -v -ra
```

Workflow configuration describes intended coverage, not evidence that a release passed. Check the selected revision's completed jobs and per-trial artifacts before reporting full-release verification. A passing PR sample does not establish that every task passed. Nightly covers the selected release, including its environment and deployment-profile combinations. Newly registered failures absent from that release are outside this inventory. Derive task counts from the selected manifest rather than copying counts from an earlier audit.

## Shared support (`tests/support/`)

| Module | Purpose |
|--------|---------|
| `integration_base.py` | Session/env/failure workflow test bases |
| `integration_pipeline.py` | Ordered agent pipeline steps and credential probes |
| `prerequisites.py` | Docker, Containerlab, and image availability checks |
| `api_smoke.py` | Live API smoke mixin and JSON assertions |
| `net_env.py` | `verify_lab` assertion helpers |
| `kathara_api_base.py` | Shared Kathara API smoke test base class |

## Agent tests (`tests/agent/`)

Run agent unit tests to check configuration, authentication mapping, and output parsing without LLM calls. Live agent E2E tests exercise the sandbox workflow on a test-only BGP environment with `link_down`, on each [sandbox runtime](../operations/agent-sandbox.md#choose-a-sandbox-runtime) you set up.

| Module | Agent | Unit tests | External requirements |
|--------|-------|------------|-------------------|
| `test_agent_config.py` | shared config | agent model/env resolution, judge env | None |
| `test_codex_cli.py` | `cli.codex` | Codex TOML/display/worker config | None (unit tests) |
| `test_claude_cli.py` | `cli.claude` | Claude JSON/display/auth helpers | None (unit tests) |
| `test_opencode_cli.py` | `cli.opencode` | OpenCode MCP/provider/max_steps helpers | None (unit tests) |
| `test_dsh_cli.py` | `cli.dsh` | DeepSeek Harness MCP/env/max_steps helpers | None (unit tests) |
| `test_npm_stage.py` | `cli.opencode`, `cli.dsh` | Host npm prefix staging for sandbox CLIs | None (unit tests) |
| `test_langgraph_max_steps.py` | `byo.langgraph` | `max_steps` counts LLM turns | None |
| `test_mcp_agent_bootstrap.py` | `byo.mcp_agent` | import hygiene regression | None |
| `test_sade.py` | `community.sade` | SDK env + MCP adapter | None (unit tests) |
| `test_claude_sdk.py` | `sdk.claude_sdk` | SDK env + MCP adapter | None (unit tests) |
| `test_codex_sdk.py` | `sdk.codex_sdk` | auth/reasoning + MCP TOML | None (unit tests) |
| `test_mcp_read_timeout.py` | shared MCP | client read-timeout configuration | None |
| `test_sbx.py` | sandbox | sbx manager, credentials, proxy | None |
| `test_sandbox.py` | sandbox | task, redaction, E2B connection settings | None |
| `test_model_calls.py` | sandbox | model call record, LLM request budget, host-authoritative metrics | None |
| `test_agent_isolation_contract.py` | sandbox | no file copied into a sandbox names NIKA | None |
| `test_diagnosis_agent.py` | shared contract | phase bookends, report freeze, in-sandbox phase runner | None |
| `test_model_proxy.py` | sandbox | model proxy request adaptation and credential swap | None |
| `test_subscription.py` | sandbox | Host subscription logins, Codex login refresh, sandbox placeholders | None |
| `test_sandbox_tunnel.py` | sandbox | host tunnel for E2B sandboxes | None |
| `test_sandbox_security.py` | sandbox | microVM security probe | sbx + Docker |
| `test_sandbox_isolation.py` | sandbox | distinct gateway ports + cross-sandbox MCP policy isolation | unit; sbx for peer-gateway probe |
| `test_sandbox_e2b.py` | sandbox | an E2B sandbox reaches only its tunnel, no other host port and no internet | E2B service (`E2B_API_KEY`) |
| `test_sandbox_agents.py` | sandbox | E2E of every built-in agent (test BGP fixture / `link_down`); `Sandbox*` classes on sbx, `E2b*` classes on E2B. Claude Code, Codex, OpenCode, and DeepSeek Harness (CLI and SDK) also require a live `skill-loading-check` invocation. With a custom endpoint, also checks that no model request, and nothing in the kept sbx sandbox, names NIKA | See [Live agent credentials](#live-agent-credentials) |

### Live agent credentials

Choose the agent tests that match your available credentials. Set API keys and test overrides in the repository-root `.env` or process environment. Missing credentials skip the corresponding tests; you can still run unit tests and mock-agent E2E with no LLM account. Live calls use your provider's API billing or subscription quota. A present credential does not guarantee access to the selected model or available quota.

| Live E2E coverage | Provider and model | Required credentials |
|-------------------|--------------------|----------------------|
| Codex CLI/SDK sandbox agents; Codex sandbox benchmark | `openai`, default `gpt-5-mini` (or the OpenAI-family override below) | `OPENAI_API_KEY`; or NIKA's [Codex login](../operations/agent-sandbox.md#subscriptions) with Codex access |
| OpenCode and DeepSeek Harness sandbox agents and sandbox benchmark | Same OpenAI-family provider/model as Codex | Selected provider's API key. Subscriptions do not authenticate these CLIs. |
| BYO sandbox agents | `openai`, default `gpt-5-mini` (or the OpenAI-family override below) | Selected provider's API key; for `custom`, `NIKA_TEST_CUSTOM_BASE_URL` and `NIKA_CUSTOM_API_KEY` if required. Subscriptions do not authenticate BYO agents. |
| Claude CLI/SDK and SADE sandbox agents; Claude sandbox benchmark; Kubernetes Claude agent E2E | Default `deepseek` / `deepseek-v4-flash` | `DEEPSEEK_API_KEY`; no Claude subscription required |
| The same Claude-family tests with the Anthropic override below | `anthropic`, explicit account-accessible Claude model | `ANTHROPIC_API_KEY` (legacy `ANTHROPIC_AUTH_TOKEN` also works); or a Claude subscription with Claude Code access as `CLAUDE_CODE_OAUTH_TOKEN` |
| The same Claude-family tests with the custom override below | `custom`, explicit model served by your endpoint | `NIKA_TEST_CUSTOM_BASE_URL`, plus `NIKA_CUSTOM_API_KEY` if the endpoint requires one |
| BYO LangGraph/MCP Agent/AutoGen pipelines in `test_agent_pipeline_contract.py`; curated release live E2E | Fixed DeepSeek configuration | `DEEPSEEK_API_KEY`; the Claude/Codex overrides below do not apply |
| Sandbox security and isolation probes | No LLM calls | No LLM key or subscription; authenticated sbx runtime, or an E2B service for `test_sandbox_e2b.py` |

Sandbox tests require a working Docker engine and a [sandbox runtime](../operations/agent-sandbox.md#set-up-the-runtime). Each sandbox pipeline and benchmark test class has an sbx variant (`Sandbox*`), which runs after `sbx login`, and an E2B variant (`E2b*`), which runs when `E2B_API_KEY` is set, against the service in your run config (`nika.sandbox.url`, else `E2B_DOMAIN`, else E2B cloud). Docker login is separate from LLM authentication. Claude, Codex, and BYO Python packages come with the sandbox. OpenCode and DeepSeek Harness also need [Node.js](https://nodejs.org/) 22+ with npm on the host so NIKA can stage their CLIs. Kubernetes agent E2E also needs privileged Kathara/k3s support; the BYO Containerlab pipeline needs `clab` and `gnmic`.

For **API-key mode**, NIKA keeps the selected provider's key on the host (see [API keys](../operations/agent-sandbox.md#api-keys)). An API key uses the provider's API account; a ChatGPT or Claude subscription is an alternative authentication path for the corresponding sandbox agents, not an API key for BYO frameworks. See [OpenAI authentication](https://learn.chatgpt.com/docs/auth) and [Docker's Claude authentication](https://docs.docker.com/ai/sandboxes/agents/claude-code/#authentication).

For subscription mode, complete the [subscription login](../operations/agent-sandbox.md#subscriptions) on the host; it covers every runtime.

Use these test-only overrides to select a model your account can access. Selecting Anthropic or custom without a model, or an unsupported provider, stops collection with a configuration error:

| Variable | Default | Applies to |
|----------|---------|------------|
| `NIKA_TEST_ANTHROPIC_PROVIDER` | `deepseek` | Claude CLI/SDK, SADE, Claude sandbox benchmark, Kubernetes Claude E2E; accepts `deepseek`, `anthropic`, or `custom` |
| `NIKA_TEST_ANTHROPIC_MODEL` | `deepseek-v4-flash` for DeepSeek; required for Anthropic and custom | The same Claude-family tests |
| `NIKA_TEST_CUSTOM_BASE_URL` | None | Endpoint (`agent.base_url`) for the custom override; the endpoint must serve the Anthropic `/v1/messages` route |
| `NIKA_TEST_OPENAI_PROVIDER` | `openai` | Codex CLI/SDK, OpenCode, DeepSeek Harness, and BYO sandbox agents; accepts `openai`, `deepseek`, or `custom` (with `NIKA_TEST_CUSTOM_BASE_URL`) |
| `NIKA_TEST_CODEX_MODEL` | `gpt-5-mini` | The same OpenAI-family sandbox agents, and the Codex, OpenCode, and DeepSeek Harness sandbox benchmarks |

For example, with an Anthropic API key or Claude subscription login configured, replace `YOUR_CLAUDE_MODEL` with a model available to that account:

```bash
NIKA_TEST_ANTHROPIC_PROVIDER=anthropic \
NIKA_TEST_ANTHROPIC_MODEL=YOUR_CLAUDE_MODEL \
uv run pytest tests/agent/test_sandbox_agents.py -k 'Claude or Sade' -v
```

With an OpenAI API key or sbx ChatGPT login configured, replace `YOUR_CODEX_MODEL` with an accessible model:

```bash
NIKA_TEST_CODEX_MODEL=YOUR_CODEX_MODEL \
uv run pytest tests/agent/test_sandbox_agents.py -k Codex -v
```

With a self-hosted endpoint that serves the Anthropic `/v1/messages` route, replace the model and URL with yours:

```bash
NIKA_TEST_ANTHROPIC_PROVIDER=custom \
NIKA_TEST_ANTHROPIC_MODEL=YOUR_MODEL \
NIKA_TEST_CUSTOM_BASE_URL=http://YOUR_HOST:8000/v1 \
uv run pytest tests/agent/test_sandbox_agents.py -k 'ClaudeCli' -v
```

These tests choose provider/model pairs independently of `config/nika.yaml`. DeepSeek or custom endpoint keys do not satisfy the OpenAI check; Anthropic or custom keys do not satisfy the DeepSeek check.

### Agent test commands

```shell
# All agent tests (missing prerequisites skip live tests)
uv run pytest tests/agent/ -v

# Sandbox unit tests only (no sbx/lab)
uv run pytest tests/agent/test_sbx.py tests/agent/test_sandbox.py -v

# Security probe (sbx + MCP gateway)
uv run pytest tests/agent/test_sandbox_security.py -v

# Cross-sandbox isolation (unit + sbx peer-gateway probe)
uv run pytest tests/agent/test_sandbox_isolation.py -v

# E2B sandbox isolation (E2B_API_KEY)
uv run pytest tests/agent/test_sandbox_e2b.py -v

# Sandbox E2E (credentials and model overrides above).
# Template images preload when a sandbox agent is configured; manual pull if needed:
#   docker pull docker/sandbox-templates:codex-docker
#   docker pull docker/sandbox-templates:claude-code-docker
#   docker pull docker/sandbox-templates:shell-docker
# Missing images skip CLI cases.
uv run pytest tests/agent/test_sandbox_agents.py -v

# Only the E2B variants
uv run pytest tests/agent/test_sandbox_agents.py -k E2b -v
```
## Benchmark tests (`tests/benchmark/`)

Covers `nika benchmark run` / resume / release orchestration and runner YAML load contracts (`alias`, `migrate`). Offline inject-param generation, ISP option/symptom targeting, healthy-case rules, and task-label contracts live next to their packages (`tests/nika/problems/`, `tests/nika/net_env/isp/`, `tests/nika/workflows/`). Bare `nika benchmark run` (no `SCENARIO`, `--config`, `--release`, or `benchmark.release`) runs the candidate pool at `benchmark/working/pool`.

| Module | Purpose |
|--------|---------|
| `test_release.py` | Freeze/preflight/job metadata on mini releases |
| `test_release_tasks.py` | Published release task IDs, admission classes, and deployed trials pinned by `tests/fixtures/benchmark/release_tasks.json`; task-ID refusals and the task-list hash check |
| `test_score_reply.py` | The engine's `score` reply, the frontend's `eval_metrics.json` pinned by `tests/fixtures/benchmark/score_cases.json`, and engine scoring that reads only `submission.json` and `ground_truth.json` |
| `test_trials.py` | Trial / release runs: cases×K trials, resume, agent_failed retain, isolation, `runtime/benchmark_runs` progress; Docker E2E mini-release run |
| `test_batch.py` | Parallel mock batch under shared `trials/` layout (`--config`, `n_trials=1`) |
| `test_sandbox_benchmark.py` | Claude, Codex, OpenCode, and DeepSeek Harness sandbox single/parallel (`--batch-size 2`), and a `byo.langgraph` trial of a release that pins a benchmark engine, on sbx and E2B |
| `test_engine_container_e2e.py` | Oracle trials on a commit-built or manifest-pinned engine, with optional in-process comparison; see [Verify benchmark engines](#verify-benchmark-engines) |
| `test_curated_release_contract.py` | Test-only curated rows from `0.2.0` `test` split: subset contract, mock pack/validate, timeout+continue |
| `test_curated_release_e2e.py` | Live Docker + `byo.langgraph` / DeepSeek on the curated subset (batch, resume, summary, pack/validate) |
| `test_alias_load.py` | Reject legacy scenario aliases / invalid workload columns |
| `test_migrate.py` | Benchmark YAML migrate → `root_causes` |
| `helpers.py` | Load inject params from bundled benchmark YAML |
| `curated.py` / `fixtures/curated_0_2_0_test.yaml` | Curated 0.2.0 test-split rows (tests only; not a published release) |

Related (moved out of this directory):

| Module | Purpose |
|--------|---------|
| `tests/nika/problems/test_inject_resolve.py` | Offline inject-target resolve/validate for YAML generation |
| `tests/nika/net_env/isp/test_isp_options.py` | ISP deploy-option selection + row normalize/fingerprint |
| `tests/nika/net_env/isp/test_isp_bgp_symptom.py` | ISP BGP inject symptom host / probe target attachment |
| `tests/nika/workflows/test_healthy_cases.py` | Healthy (no-fault) case normalize + selected YAML coverage |
| `tests/nika/workflows/test_multi_fault_benchmark_row.py` | Compound task label format/parse and multi-fault fingerprint contracts |

```shell
uv run pytest tests/benchmark/test_release.py -v
uv run pytest tests/benchmark/test_release.py -v -k DockerSmoke   # requires Docker
uv run pytest tests/benchmark/test_trials.py -v
uv run pytest tests/benchmark/test_trials.py -v -k ReleaseRunE2E  # requires Docker
uv run pytest tests/benchmark/test_batch.py -v                 # requires Docker
uv run pytest tests/benchmark/test_sandbox_benchmark.py -v    # sbx or E2B + live agent credentials
uv run pytest tests/benchmark/test_curated_release_contract.py -v
# Live curated path (serial; needs Docker + DEEPSEEK_API_KEY; avoid parallel k8s/llmd suites)
uv run pytest tests/benchmark/test_curated_release_e2e.py -m live -v
```

## Leaderboard tests (`tests/leaderboard/`)

Covers `nika leaderboard template|submit` (submit packs and validates before opening PRs). The default suite does not require Docker. Submissions require a filled `metadata.yaml` and `README.md`. See the [leaderboard submission guide](../benchmarks/leaderboard-submission.md).

| Module | Purpose |
|--------|---------|
| `test_pack_validate.py` | Schema/pack/validate unit tests (coverage, hashes, secrets, bad meta) |
| `test_submit_unit.py` | Mocked submit (direct push + fork path) |
| `test_e2e_release_pack.py` | Mocked `run_benchmark_from_release` → template → pack → validate |
| `test_e2e_release_submit.py` | Mocked release → submit (pack + validate + PRs, no network) |
| `test_e2e_submit_github.py` | Opt-in live draft PR + close (`NIKA_LEADERBOARD_E2E=1`) |

```shell
uv run pytest tests/leaderboard/ -v
uv run pytest tests/leaderboard/test_e2e_release_pack.py -v
uv run pytest tests/leaderboard/test_e2e_release_submit.py -v
NIKA_LEADERBOARD_E2E=1 uv run pytest tests/leaderboard/test_e2e_submit_github.py -v
```

## Integration pipeline (`tests/nika/workflows/integration/`)

| Module | Purpose |
|--------|---------|
| `test_pipeline_kathara.py` | Kathara pipeline: env → inject → MCP → mock agent → close → metrics → summary |
| `test_pipeline_clab.py` | Containerlab min3clos pipeline (same steps) |

```shell
uv run pytest tests/nika/workflows/integration/test_pipeline_kathara.py -v   # requires Docker
uv run pytest tests/nika/workflows/integration/test_pipeline_clab.py -v      # requires containerlab + gnmic
```

## Service tests (`tests/nika/service/`)

MCP gateway wiring and MCP server tool delegation are **not** unit-tested in isolation; they are covered by the workflow integration pipelines (`test_pipeline_kathara`, `test_pipeline_clab`, agent pipelines) and live API smokes where applicable.

| Directory / module | Purpose |
|--------------------|---------|
| `pingmesh/test_parser.py` | Ping output parsing (`loss`, RTT, unreachable) |
| `pingmesh/test_endpoints.py` | Endpoint discovery and Containerlab data-plane IP selection |
| `pingmesh/test_engine.py` | Snapshot orchestration, pair sampling, per-pair timeouts, scenario isolation intent, anomaly summary |
| `pingmesh/test_integration.py` | Live `pingmesh` telemetry: the mesh records healthy probes, then a flow-selective failure |
| `kathara/test_kathara_*.py` | Live Kathara API smoke tests (Docker) |
| `containerlab/test_containerlab_api.py` | Live Containerlab API smoke tests |
| `containerlab/test_srl_api.py` | SRL API parsing/script logic (mocked runtime) |

```shell
uv run pytest tests/nika/service/pingmesh/ -v
uv run pytest tests/nika/service/pingmesh/test_integration.py::TestContinuousMesh -v
```

## Problem injection (`tests/nika/problems/`)

| Module | Backend | Purpose |
|--------|---------|---------|
| `test_failure_inject_contract.py` | Kathara + Containerlab | **Verify-only**: parametrized inject + ground-truth via `verify_fault` |
| `test_symptom_contracts.py` | none | Symptom contract registry + gray probe unit coverage |
| `test_scenario_failure_compat.py` | Kathara | Parametrized scenario and failure compatibility sweeps (inject + verify) |
| `test_pmtu_blackhole_combo.py` | Kathara | MTU + Frag Needed filter black-hole combo |
| `test_failure_e2e.py` | Kathara + Containerlab | Parametrized inject, artifact verification, symptom evaluation, and recovery; core cases include sender resource contention |
| `test_web_dos_attack.py` | Kathara | Web DoS: separate verify-only and symptom suites |

```shell
uv run pytest tests/nika/problems/test_symptom_contracts.py -v
uv run pytest tests/nika/problems/test_failure_inject_contract.py -v
```

Artifact `verify_fault` gates `nika failure inject`. Symptom checks use the unified test API `nika.validation.symptom.evaluate_symptom` (per-failure contracts + custom handlers). User workflows must not import that package. Gray/statistical failures use heavier probes inside `evaluate_symptom`. Every failure declares a probe that measures its effect.

## Network environment (`tests/nika/net_env/`)

Startup uses fast `startup_verify_lab()`; full healthy baseline checks run in tests via `tests.support.scenario_evaluate.evaluate_scenario` (calls `verify_lab()`). User workflows must not import that module.

| Module | Backend | Purpose |
| --- | --- | --- |
| `test_kathara_verify.py` | FakeRuntime + Kathara | Unit tests for startup/full verify; test-only `simple_bgp` deploy and full verify |
| `test_scenario_e2e.py` | Kathara, Containerlab, k8s | Parametrized Docker E2E for representative scenarios |
| `test_clab_min3clos_verify.py` | Containerlab | min3clos backend, node inventory, and cross-leaf ping |
| `isp/test_isp_integration.py` | Kathara + Containerlab | ISP matrix; includes full `verify_lab` |

The last command below reproduces Nightly's reduced ISP coverage: artifact depth skips most full `verify_lab` checks, traffic replay, and the BGP boundary test. [`nightly.yml`](../../.github/workflows/nightly.yml) sets the filters Nightly uses.

```shell
uv run pytest tests/nika/net_env/test_kathara_verify.py -q -k 'not Integration'
uv run pytest tests/nika/net_env/test_scenario_e2e.py -q

NIKA_CI_VERIFY_DEPTH=artifact NIKA_CI_ISP_TOPOS=pdh,abilene,janos-us NIKA_CI_ISP_BGP_MODES=ibgp_rr \
  uv run pytest tests/nika/net_env/isp/test_isp_integration.py -q -rs  # Containerlab tests skip without clab and gnmic
```

Integration tests close only the test-tag session they create (`close_session(session_id=...)`). Do not use `nika session wipe` while other sessions are running.

## Runtime unit tests (`tests/nika/runtime/`)

Pure Python tests (no Docker): backend resolution, session index, system logger, etc.

```shell
uv run pytest tests/nika/runtime/ -v
```

## Evaluator unit tests (`tests/nika/evaluator/`)

```shell
uv run pytest tests/nika/evaluator/ -v
```

## Mock agent (test-only)

The **mock agent** (`src/nika/agents/mock/mock_agent.py`) is a deterministic stand-in for LLM-backed agents. It runs a fixed two-phase MCP tool sequence without API keys.

```shell
nika agent run -a mock -m mock-v1 -n 5 --session_id <id>
```

Mock runs expect perfect detection/RCA scores (`detection_score == 1.0`, `rca_accuracy == 1.0`) because the agent reads ground truth from the session.
