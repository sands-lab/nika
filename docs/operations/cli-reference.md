# NIKA CLI reference

Ask for help at any command level to see every flag and default implemented in your checkout.

```shell
uv run nika --help
uv run nika env --help
uv run nika env run --help
```

To pick tasks, agents, and sessions interactively instead of typing flags, run `uv run nika` to open the [interactive shell](tui.md), or use the [task browser](#browse-and-try-an-example-case).

---

Use the command index and sections below for cross-cutting conventions, non-obvious defaults, recovery rules, and safety constraints. See [run configuration](configuration.md) for settings in `config/nika.yaml` and [state directory](configuration.md#state-directory) for what Git worktrees share.

## Command tree

| Group | Purpose | Guide |
| --- | --- | --- |
| `nika session` | List, inspect, and close active sessions | [`nika session`](#nika-session) |
| `nika env` | List, render, and deploy Kathará or Containerlab environments | [Network scenarios](network-scenarios.md) |
| `nika failure` | List, describe, inject, and inspect faults in a running session | [Failure reference](failures.md) |
| `nika case` | Browse catalog presets, export a task YAML, or start an environment by hand | [Task browser](#browse-and-try-an-example-case) |
| `nika exec` | Run a shell command inside an environment container | [`nika exec`](#nika-exec) |
| `nika config` | Validate and print active settings, or set scalar YAML keys | [Run configuration](configuration.md) |
| `nika agent` | List, register, check endpoints, and run agents | [Agent reference](../agents/agent-reference.md) |
| `nika benchmark` | Run benchmark releases, YAML matrices, or single tasks; manage pools | [Benchmark configuration](../benchmarks/benchmark-configuration.md) |
| `nika eval` | Score, judge, summarize, and clean closed sessions | [Root-cause evaluation](../benchmarks/root-cause-evaluation.md) |
| `nika leaderboard` | Generate metadata templates, pack, validate, and submit official runs | [Leaderboard submission](../benchmarks/leaderboard-submission.md) |
| `nika images` | Prepare and list runtime Docker images and caches | [Runtime images](installation.md#runtime-images) |
| `nika rollout` | Run isolated task episodes for external clients | [External rollout clients](../development/rollout-clients.md) |
| `nika inspect` | Serve the local web UI for trajectories, timelines, and scores | [Session inspect](session-inspect.md) |
| `nika observability` | Monitor environment resources and benchmark progress in Grafana | [Resource monitoring](resource-monitoring.md) |
| `nika remote` | Run or probe the optional remote lab-host control plane | [Remote lab execution](remote.md) |
| `nika firecracker` | Manage saved microVM lab images for benchmark trials | [Firecracker execution](firecracker.md#manage-lab-images) |
| `nika engine` | Pre-build a published release's benchmark engine image | [`nika engine`](#nika-engine) |
| `nika traffic` | Run synthetic traffic (`od`, `web`, `matrix-replay`, `burst`) in an environment | [`nika traffic`](#nika-traffic) |
| `nika tui` | Open the interactive shell (also launched by bare `uv run nika`) | [Interactive shell](tui.md) |

## Global conventions

* **Sessions (`--session_id`):** `nika env run` prints `session_id=...` and binds commands to that session. When you omit `--session_id` and exactly one session is running, NIKA selects it; with zero or multiple running sessions, pass `--session_id` or close extra sessions.
* **Topology size (`-s` / `--size`):** Scalable environments accept `-s s`, `-s m`, or `-s l`; `-s` is optional when a scenario defines a default size (for example `k8s_lab` and `llmd_lab`, which default to `m`). Fixed environments reject `-s`. The same rule applies to `nika env run`, `nika benchmark run` (single-task mode), and `nika traffic run`.
* **Results directory (`--result_dir`):** Sets the parent folder for session and benchmark artifacts (default: `nika.result_dir` in `config/nika.yaml`, else `results/`). `nika env run`, `nika eval summary` and `nika leaderboard submit` also read `NIKA_RESULT_DIR`. CLI flags override YAML, and relative paths resolve from the repository root. Use a fresh `--result_dir` for each experiment, agent, model, split, or setting change, because `--resume` inspects only that directory.
* **Agent and endpoint flags:** `nika agent run` and `nika benchmark run` share `-a` / `--agent`, `-p` / `--provider`, `-m` / `--model`, `-n` / `--max-steps`, `-e` / `--reasoning-effort`, `--role`, `--base-url`, and `--run-config` (also `NIKA_RUN_CONFIG`). `--base-url` (`agent.base_url`) is the OpenAI-style API root, usually ending in `/v1`, and is used only with `provider=custom`, where it is required. Run `uv run nika agent list` for supported agents, providers, and effort levels; see [Agent reference](../agents/agent-reference.md) for step-limit and provider semantics.

| Command | Layout under `--result_dir` |
| --- | --- |
| `nika env run` / single-task `nika benchmark run` | `{session_id}/` |
| Ad hoc batch with `--config` | `run.json` and `trials/{task_id}__t01/` |
| Release batch with `--release` or a bundled split file | `run.json`, `RELEASE.lock.json`, and `trials/{task_id}__tNN/` for the repetitions defined by the release |

## Browse and try an example case

Run `uv run nika case browse` in an interactive terminal to pick an environment, failure, device profile, and injection preset, then start the environment, export a single-task YAML file, or print reproduction commands. It searches the working pool plus compatible registered combinations (presets without recorded end-to-end verification are marked `experimental`). Use `--catalog PATH` to search only a pool directory or YAML file. If NIKA reports a duplicate task ID, keep one definition of that preset in your catalog.

For scripts or non-interactive shells, pass `--json` or a filter selecting one preset:

```shell
uv run nika case browse --env dc_clos --failure host_missing_ip --json
uv run nika case browse --task-id TASK_ID --output my-case.yaml
uv run nika case run TASK_ID
```

* `nika case browse --output` creates a new file with the selected deployment, injection parameters and any recorded root causes. NIKA derives the task ID from the definition. Run the exported file with `uv run nika benchmark run --config my-case.yaml`.
* `nika case run TASK_ID` starts an isolated session, injects the fault, and leaves the environment running without launching an agent. Pass `--result-dir` to choose the artifact root. Starting a licensed vendor profile still requires its local image.
* To run an agent on the exact profile and target you started, pass the printed session ID to `uv run nika agent run --session_id SESSION_ID`.

## `nika session`

* `nika session ps [-a]`: list running sessions (`-a` / `--all` includes finished sessions).
* `nika session inspect [--session_id ID] [-c]`: print the session record and failure injections (`-c` / `--containers` also lists running environment containers).
* `nika session containers [--session_id ID]`: list containers in the session's environment.
* `nika session close [--session_id ID] [-y]`: undeploy one session's environment and clean up its runtime state (`-y` skips confirmation).
* `nika session wipe [-y]`: close **every** running session, stop host flap workers, and remove helper containers and leftover environment directories. Logins, monitoring data and TUI history are preserved. Avoid `wipe` on shared hosts or while another run is active.

## `nika inspect`

Start the local web UI to browse session trajectories, timelines, scores, and raw files. See [Browse sessions with `nika inspect`](session-inspect.md) for front-end setup and remote access.

```shell
uv run nika inspect [--result-dir PATH] [--host 127.0.0.1] [--port 7580] [--no-open]
```

* `--host` accepts `127.0.0.1`, `localhost`, `::1`, `0.0.0.0`, or `::` (not a specific NIC IP).
* `--port` defaults to `7580` (`0` assigns an open port) and errors if the port is busy. Pass another port to run a second dashboard.
* `--no-open` skips launching a browser (always skipped over SSH or WSL).

## `nika env`

* `nika env list`: print registered environment IDs.
* `nika env ps`: list running environment instances.
* `nika env render --scenario NAME [--check]`: generate and store the netlab router configurations of an environment that deploys stored configurations. Repeat `--scenario` for several environments. `--check` only verifies that the stored configurations match the current design and exits with status `1` when they are stale.
* `nika env run NAME [OPTIONS]`: deploy an environment, run configured validation, start a session, and print `session_id=...`.

Key deployment options (run `uv run nika env run --help` for the full list):

* `--backend kathara|containerlab`: selects the emulator backend. Multi-backend environments (`dc_clos` and supported ISP scenarios) default to `kathara`.
* `--device-profile frr|iosxr|routeros|nokia_srlinux|sonic`: defaults from `--backend` (`frr` on Kathará, `nokia_srlinux` on Containerlab). ISP environments, `dc_clos`, `campus_lan`, and `enterprise_branch` support `iosxr` and `routeros` on Kathará (size `s` only for RouterOS, and size `s` for IOS XR on `dc_clos`); `dc_clos`, `min3clos`, and Containerlab ISPs support `nokia_srlinux` and `sonic`. See [Multi-vendor routers](multi-vendor-routers.md).
* `--telemetry KIND` (repeatable): attach `netflow`, `prometheus`, `syslog`, or `pingmesh`. Unsupported devices stay unconfigured. See [Telemetry](network-scenarios.md#telemetry).
* `--traffic PATTERN[,KEY=VALUE...]`: add a background traffic profile (for example `--traffic gravity,load_mbps=4`). See [Background traffic profiles](network-scenarios.md#background-traffic-profiles).
* ISP presets: `--igp isis|ospf` (default `isis`), `--metric-strategy constant|routing_cost|inv_capacity` (default `constant`), `--constant-metric N` (default `10`), `--bgp-mode none|ibgp_rr|ebgp` (default `none`), and `--rpki` / `--no-rpki`. NIKA rejects `--rpki`; deploy a named RPKI environment such as `isp_abilene_ebgp_rpki` instead.
* `--static-validation` / `--no-static-validation`: override `nika.static_validation.enabled` for one run. Runtime validation depth follows `nika.runtime_validation.depth` (default `light`).
* `--no-redeploy` and `--instance-tag TAG`: reuse an existing deployment or tag concurrent environment instances.

## `nika failure`

* `nika failure list`: print injectable failure IDs.
* `nika failure describe FAILURE`: print the parameter schema and an example `inject` command.
* `nika failure inject FAILURE [FAILURE ...] [--session_id ID] [--set key=value ...]`: inject one or more faults into a running session and write ground truth. Repeat `--set` for parameter overrides; with several failures, prefix each key with its failure ID (`--set mtu_mismatch.host_name=leaf1`).
* `nika failure ps [--session_id ID]`: list persisted failure injection records for one session.

## `nika exec`

Run a shell command inside an environment container for the selected session:

```shell
uv run nika exec [--session_id ID] [--timeout SECONDS] HOST COMMAND...
```

Put all `nika exec` options **before** `HOST`. Every argument after `HOST` is passed to the container shell, so a trailing `--timeout` goes to the container command instead of overriding the default `10`-second timeout. In scripts, check the output too. Kathará can report a missing host even when `nika exec` exits with code zero.

## `nika config`

* `nika config show [--run-config PATH]`: validate the run config and print effective settings without credentials.
* `nika config set KEY=VALUE... [--run-config PATH]`: update scalar YAML keys in place while preserving comments. Edit lists and maps directly in YAML.

## `nika agent`

* `nika agent list`: print built-in, custom (`src/agent/custom/`), and registered agents, along with providers and reasoning-effort levels.
* `nika agent add PATH` / `nika agent remove ID`: register or unregister an external agent project from its `nika-agent.yaml` (the project files stay untouched). See [Custom agent registration](../agents/agent-reference.md#custom-agent-registration).
* `nika agent check [-p PROVIDER] [-m MODEL] [--base-url URL] [--run-config PATH] [--json]`: verify that the configured LLM endpoint is reachable, accepts credentials, and serves the selected model without spending tokens. Exits nonzero if the endpoint is unusable.
* `nika agent run`: runs in one of two mutually exclusive modes:
  1. **Task mode (`--problem LABEL`):** deploys the environment, injects the fault with default parameters (override with repeatable `--set key=value`), runs the agent, closes the session, and writes metrics. `LABEL` is `{scenario}_{failure}` for fixed environments (or scalable environments with a default size when using that default) or `{scenario}_{s|m|l}_{failure}` for an explicit size.
  2. **Session mode (`--session_id ID`, or the sole running session):** runs the agent against an existing manually staged session without closing it afterward.

Both modes stream output and print lifecycle events to stderr; batch runs record the same events in each trial's `nika.jsonl`. Sandbox overrides (`--sandbox-backend`, `--sandbox-keep-container`, `--sandbox-cpus`, `--sandbox-memory`, `--sandbox-offline-sdk-wheels` / `--no-sandbox-offline-sdk-wheels`, `--sandbox-proxy`) override `nika.sandbox.*` for one run; see `uv run nika agent run --help` and [Run agents in sandboxes](agent-sandbox.md).

## `nika benchmark`

Runs the full evaluation pipeline: deploy environment, inject fault, run agent, close session, and compute rule-based metrics. Run `nika eval judge` and `nika eval summary` afterward when needed.

### Batch mode

Omit the `SCENARIO` positional argument to run a batch. Choose either `--release` (alias `-d`) or `--config`. With neither flag, NIKA uses `benchmark.release` if configured, otherwise `benchmark/working/pool`.

Use a separate results directory for each batch. These examples run a published split and a working matrix.

```shell
uv run nika benchmark releases
uv run nika benchmark run --release 0.2.0 --split test --result_dir results/my-run
uv run nika benchmark run --config benchmark/working/cases.yaml --result_dir results/working
```

* `nika benchmark releases [--all]`: lists published releases and runs preflight checks on the default release (`--all` checks every release).
* **Published releases (`--release`):** validates the release manifest and its pinned benchmark engine before deploying tasks. The engine supplies its own environments, failures, MCP tools, and scoring rules, and prepares its lab images on deploy (Docker Buildx is required for image builds such as ONOS). Use separate Docker daemons for concurrent runs of different releases because their lab images can share tags.
* **Console output:** `--output-mode human` (default) opens a Rich live dashboard on a TTY and starts a background `nika inspect` server for `--result_dir`; `--output-mode agent` prints plain line logs with no alt-screen UI or inspect server. Pass `-y` / `--yes` to skip confirmation (also skipped when stdin is not a TTY) and `-v` / `--verbose` for per-trial operational lines.

### Task IDs

Copy a task ID from the same release and split you plan to run. In `list`, `describe` and `run`, passing `--config benchmark/releases/0.2.0/test.yaml` selects the same release engine and task IDs as `--release 0.2.0 --split test`. The first command that needs the engine may build its image.

```shell
uv run nika benchmark list --release 0.2.0 --split test
uv run nika benchmark describe TASK_ID --release 0.2.0 --split test
uv run nika benchmark run --release 0.2.0 --split test --task-id TASK_ID__t01 --result_dir results/one-case
```

* `nika benchmark list`: with no `--release` or `--config`, lists release manifests without preflight; with either flag, lists `SCENARIO`, `FAILURE`, `DEPLOY`, and `TASK_ID` (`--json` for scripts).
* `nika benchmark describe TASK_ID` accepts a task ID or trial directory name. Add `--oracle` to see the [reference diagnosis](../benchmarks/oracle-solver.md) when the engine supports offline lookup.
* `nika benchmark run --task-id ID` (repeatable): runs all trials for a `task_id` or one trial slot for `{task_id}__tNN`, failing before deployment if an ID is unknown. Without `--task-id`, release runs execute mandatory tasks and skip [optional vendor-twin tasks](../benchmarks/benchmark-configuration.md#optional-vendor-twin-tasks).
* `--skip-licensed` skips ad hoc tasks requiring licensed IOS XR or RouterOS images. Release runs reject this option.
* `--device-profile NAME` filters ad hoc tasks by router platform. Repeat it to select several platforms. NIKA uses an explicit `device_profile` first, then `nokia_srlinux` for Containerlab rows, the environment's native platform, or `frr`. Release runs reject this option.

### Run layout and artifacts

To review the trial above, run `uv run nika inspect --result-dir results/one-case` or open `results/one-case/trials/TASK_ID__t01/eval_metrics.json`. The [summary score](../benchmarks/root-cause-evaluation.md#aggregate-leaderboard-and-nika-eval-summary) covers the whole split, even when `--task-id` runs only one trial. Missing trials contribute zero.

See the [results layout](#global-conventions) for other run types. Live batch progress is stored under `runtime/benchmark_runs/{run_id}.json`.

### Batch run options

To resume, repeat the original command with the same `--result_dir`. Keep the agent, model, provider, budgets, reasoning effort, role, trial count, timeouts, official mode, submission policy, release, split and scoring settings unchanged. NIKA checks the recorded engine image ID and agent settings, including `fixed_model`, `enable_skills` and `submit_reject_limit`. Use a new directory when changing settings or engines.

| Option | Effect on selected trials |
| --- | --- |
| `--resume` (default in `benchmark.resume`) | Keep completed `success` and `agent_failed` trials except for `infra_error`. Recover missing outcomes or metrics from saved artifacts when possible. Replace incomplete, running, endpoint and infrastructure failures. |
| `--no-resume` | Delete and rerun the selected trials. Leave other trials untouched. |

If scoring, saving a recovered result or cleanup fails, the trial stays pending with its files intact. Check the recorded engine, disk space and file permissions before resuming. For a session conflict, check the directory and run `uv run nika session inspect --session_id ID`.

<a id="rerun-infra-error-trials"></a>

**Rerun trials with `infra_error`**

Repeat the command with `--resume`. Every selected trial with `score_status=infra_error` appears as pending. After confirmation, NIKA cleans up the previous attempt and replaces its artifacts and metrics. Release runs use the pinned engine. Other runs use the installed scorer. Retry passes follow the same rule.

**Scheduling and limits**

* `--batch-size` and `--heavy-batch-size` each default to `1`. Heavy trials (Containerlab, Kubernetes, LLMD, XRd, RouterOS, and size `l`) run separately. Restored Firecracker labs use light slots and require available huge pages.
* `--case-timeout SECONDS` limits each worker, including setup and lab image pulls. It defaults to `benchmark.case_timeout_sec`. Set `0` to disable it. Initial Firecracker image builds occur before the timer starts.
* `nika.mcp.read_timeout_sec` limits each MCP call (120 seconds). `agent.timeout_sec` limits total agent time (1800 seconds, `0` disables). `--max-steps` caps model requests per phase. Check active defaults with `uv run nika config show`.
* `--retry-passes N` defaults to `benchmark.retry_passes`. A positive value overrides `--abort-on-error`. Retries stop after `N` extra passes, when nothing is pending or when a pass makes no progress.
* `--continue-on-error` is the default for official releases. Ad hoc runs use `benchmark.continue_on_error`. With `--abort-on-error`, setup, endpoint, infrastructure and worker errors stop the batch. An agent failure with a normal worker exit allows it to continue.
* `--session-tag TAG` adds a tag to session IDs. For releases, `--role ROLE` must match the access policy.

#### Trial timeouts and worker exits

`Ctrl+C` and batch aborts cancel only this batch’s workers, including workers starting with timeouts disabled. Cancelled workers leave no crash report. Resume incomplete trials with `--resume`.

On timeout, NIKA sends `SIGTERM` and allows 60 seconds for cleanup before `SIGKILL`. For a timeout or crash, inspect `worker-crashes/<trial-id>.json` and the trial’s `run.json`. If the outcome is missing or `error`, retry with `--resume`.

| Outcome | Meaning and scoring | Next action |
| --- | --- | --- |
| `success` | Valid submission recorded and any schedule finished cleanly. `score_status=grading_error` leaves scores `null`. | `--resume` skips complete trials and recovers missing metrics when eligible. |
| `agent_failed` | Finished without a valid submission with counted agent activity. `score_status=no_submission` scores `0.0`; `score_status=infra_error` leaves scores `null`. | Check `score_status`; see [Rerun trials with `infra_error`](#rerun-infra-error-trials) when `infra_error`. |
| `endpoint_failed` | Logged or inferred model endpoint failure (including timeout or signal while model calls took at least 80% of agent wall time). Ungraded. | Rerun with `--resume`. |
| `infra_failed` | Infrastructure error or worker exit without agent or endpoint cause. Ungraded. | Fix the cause, then `--resume` (start a new `--result_dir` if the fix changes run identity, such as `max_tokens`). |

See [counted agent failures](../../specs/benchmark-contracts.md#counted-agent-failures) for exact classification rules.

### Single-task mode and pool management

* **Single-task mode:** pass `SCENARIO --problem FAILURE` plus `-s` (if scalable) and every inject parameter via `--set key=value` (missing inject parameters are rejected). Each run creates and closes its own environment under `{result_dir}/{session_id}/`.
* **Pool and release commands** (see [Benchmark configuration](../benchmarks/benchmark-configuration.md) and `uv run nika benchmark <subcmd> --help`):
  * `nika benchmark generate [--output DIR] [--validated-only]`: build the candidate pool in a dedicated directory (default `benchmark/working/pool`). NIKA rejects unrelated YAML files and links before updating the pool.
  * `nika benchmark validate-profiles [FILTERS] [--list] [--rerun]`: run one task per `(environment, device_profile, failure)` cell sequentially under `/tmp/nika-heavy-lab.lock` and record results in `benchmark/working/validation/device_profiles.yaml`.
  * `nika benchmark select [--pool DIR] [--output PATH] [--seed 42] [--skip-audit]`: write selected tasks to `benchmark/working/cases.yaml` by default. Choose an output file outside the pool. Keep the audit enabled for release candidates.
  * `nika benchmark freeze --version VER --source DIR [--engine-tag TAG] [--engine-image IMAGE] [--admission PATH]`: create an immutable release under `benchmark/releases/VER/`. Requires a matching admission receipt on a clean commit with local images present and refuses to overwrite an existing release.
  * `nika benchmark migrate --input IN --output OUT --report RPT [--allow-unresolved]`: add `root_causes` to a task matrix. Use a separate report path. If any task cannot be mapped, NIKA writes the report and exits with status `1`. Add `--allow-unresolved` to save the matrix with unresolved tasks marked.

## `nika eval`

Eval commands operate on **closed** sessions only. Run `uv run nika eval <subcmd> --help` for filters and formatting options.

* `nika eval metrics [--session_id ID] [--result_dir PATH]`: **overwrites** `eval_metrics.json` for the selected closed session, or every closed session under `--result_dir` when `--session_id` is omitted. Uses the release's pinned scorer for release trials and the installed scorer for ad-hoc runs; see [Run offline eval](../benchmarks/root-cause-evaluation.md#run-offline-eval).
* `nika eval judge -p PROVIDER -m MODEL [--session_id ID] [--result_dir PATH]`: writes `llm_judge.json` (`-p` and `-m` configure the judge only).
* `nika eval summary [FILTERS] [-o PATH] [--result_dir PATH] [--report|--no-report] [--json PATH]`: aggregates finished sessions into CSV (default `{result_dir}/0_summary/evaluation_summary.csv`) and prints the terminal report (also printed automatically after `nika benchmark run`). Only `scored` trials contribute non-zero values; missing and ungraded trials count as `0` over the denominator. For official leaderboard scores on releases with optional vendor twins, use the packed submission metrics rather than unfiltered `nika eval summary`; see [aggregation rules](../benchmarks/root-cause-evaluation.md#aggregate-leaderboard-and-nika-eval-summary).
* `nika eval clean` deletes finished sessions under the configured results directory, their runtime and index records, and the summary CSV. Check the path in the confirmation prompt before proceeding. Use `-y` to skip confirmation. If NIKA finds active sessions, it stops unless you pass `--force` to skip those sessions.

## `nika leaderboard`

Pack, validate, and submit official release runs to the leaderboard (`sands-lab/nika-leaderboard`) and trajectories dataset (`nika-bench/nika-trajectories`). Requires authenticated `gh` and `HF_TOKEN`; pack or validate failures exit before any remote action. See [Leaderboard submission](../benchmarks/leaderboard-submission.md) for metadata, open-weight pinning (`--hf-model`, `--hf-revision`, `--proprietary`), and [validation errors](../benchmarks/leaderboard-submission.md#validation-errors).

```shell
uv run nika leaderboard template -o results/my-run/submission
uv run nika leaderboard submit --result_dir results/my-run --submission results/my-run/submission [--dry-run]
uv run nika leaderboard validate PACKAGE [--format text|json|markdown] [--release-source official|local]
```

`nika leaderboard validate` exits with status `1` when it finds errors, in every output format. Use `--release-source local` for offline checks only.

## `nika observability`

`on`, `off [--purge]`, `status`, `links`, `share`, and `unshare` manage the local Grafana, Prometheus, and cAdvisor stack and run dashboard links. See [Monitor benchmarks and lab resources](resource-monitoring.md).

## `nika remote`

`serve [--host 127.0.0.1] [-p 8700]` starts the optional lab-host control plane. Set `--host` to the lab host's private address so that another machine can connect. `health [--url URL]` probes `/health`. Only the health check is public. Configure `NIKA_REMOTE_TOKEN` on the agent host and use a private network or VPN. See [Remote lab execution](remote.md).

## `nika engine`

`nika engine build <ref>` pre-builds the benchmark engine image for a release Git tag or commit (otherwise `nika benchmark run --release` builds it on demand). See [benchmark release contracts](../../specs/benchmark-contracts.md#b-lifecycle-protocol).

## `nika traffic`

Generates synthetic traffic against a deployed environment (uses the current session by default, or `--session_id`, or `--lab` with `-s` when scalable). Run `uv run nika traffic run --help` for full generator options.

* `nika traffic list`: prints supported traffic types (`burst`, `matrix-replay`, `od`, `web`).
* `nika traffic fetch sndlib --topo NAME [--force]`: downloads and normalizes dynamic SNDlib traffic into `.nika_cache/sndlib/traffic/<topo>/`.
* `nika traffic run TYPE [OPTIONS]`:
  * `od`: pass exactly one of `--od-json PATH`, `--mesh-mbps N`, or `--all-to-host HOST --mbps N`. Supports `--background`.
  * `matrix-replay`: replays SNDlib `--mode demands|dynamic` matrices on ISP stub hosts (`pc_<router>`). Supports `--background` and `--max-intervals N`.
  * `burst`: synchronized iperf3 flows (`--sources A,B --destination NODE`); always runs in the foreground (`--background` is ignored).
  * `web`: ApacheBench browsing against scenarios with declared web URLs (`--no-loop` runs once); always blocks the CLI (`--background` is not supported).
