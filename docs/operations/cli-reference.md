# NIKA CLI reference

This reference is for operators and script authors who need the complete NIKA command surface. The Python package lives in `src/nika/cli/`.

Implementation: [`main.py`](../../src/nika/cli/main.py) registers the command groups; [`commands/`](../../src/nika/cli/commands/) contains option parsing and delegates reusable behavior to [`workflows/`](../../src/nika/workflows/).

Entry point: `nika` (see `[project.scripts]` in `pyproject.toml`). During development use `uv run nika …`.

Sessions (`runtime/`) and caches (`.nika_cache/`) live in the main Git checkout and are shared by all its worktrees (see [State directory](configuration.md#state-directory)). Everything else stays in the checkout the `nika` package is installed from: results default to its `results/`, benchmark data comes from its `benchmark/`, credentials load from its `.env`, and operational settings load from its `config/nika.yaml`. For example, a worktree at `/srv/nika-feature` of `/srv/nika` keeps sessions in `/srv/nika/runtime/` but writes results to `/srv/nika-feature/results/`. See the [run configuration reference](configuration.md).

## Command tree

| Group | Purpose |
|--------|---------|
| `nika session` | List, inspect, and close active troubleshooting sessions |
| `nika env` | List / deploy Kathará or Containerlab scenarios and create a session |
| `nika failure` | List, describe, inject, and inspect faults for a running session |
| `nika case` | Browse catalog presets, export a case, or start a manual troubleshooting lab |
| `nika exec` | Run a shell command inside a lab host container |
| `nika config` | Show the effective run config, set common keys, or migrate legacy `.env` ops into YAML |
| `nika agent` | Run an end-to-end task, or run an agent on a selected session |
| `nika benchmark` | Full pipeline for benchmark YAML rows or a single `(scenario, problem)` case |
| `nika eval` | Metrics, LLM judge, and offline summary CSV for closed sessions |
| `nika leaderboard` | Write a submission template, then pack, validate, and submit scores (GitHub PR) and trajectories (HF PR) from an official release run |
| `nika inspect` | Local web UI for session trajectories, merged timelines, and scores |
| `nika observability` | Turn monitoring of benchmark progress and lab CPU and memory `on` / `off`, viewed in Grafana; see [monitor benchmarks and lab resources](resource-monitoring.md) |
| `nika remote` | Optional lab-host control plane (`serve` / `health`); see [remote lab execution](remote.md) |
| `nika engine` | Build the benchmark engine image of a published release; see [benchmark engine](#nika-engine) |
| `nika traffic` | Synthetic traffic (`od`, `web`, `matrix-replay`, `burst`) against the running lab |
| `nika tui` | Interactive shell with slash commands and guided forms over this CLI (bare `nika` in a terminal opens it too); see [interactive shell](tui.md) |

Use `nika <group> --help` and `nika <group> <command> --help` for generated option text.

## Browse and try an example case

Run the browser in an interactive terminal:

```shell
uv run nika case browse
```

Select an environment, failure, deployment profile, and injection preset. Type to search, use Up/Down to move, and press Enter to select. Escape returns to the previous choice; Ctrl+C exits. The browser skips steps with one option and lists smaller topology sizes first. You can preselect fields:

```shell
uv run nika case browse --env dc_clos --failure host_missing_ip
```

Review the task ID and injection parameters, then choose to start the lab, export a single-case YAML file, or show a reproduction command. Starting creates an isolated session and injects the selected failure. It leaves the lab running for manual diagnosis and prints the session ID and cleanup command. It does not start an agent. Starting requires the scenario's lab backend and Docker images, just as `nika env run` does.

The default browser combines `benchmark/working/pool` with compatible registered failure/scenario/size combinations missing from that pool. This includes labs excluded from benchmark generation, such as `iosxr_simple_bgp`. NIKA generates missing injection presets with the existing target enumerator and checks their parameters and ground truth offline. It reports combinations with no legal target rather than offering them as runnable. The browser does not change the working pool or published benchmarks. Use `--catalog PATH` to restrict discovery to a particular pool directory, candidate YAML, or flat cases YAML.

The menus, preview, and JSON output label cases as `experimental` when NIKA has no recorded E2E validation for them. Catalog membership alone does not establish runtime validation, so current catalog presets also carry this label. The `case_source` JSON field distinguishes catalog presets from generated presets. Deployment profiles and injection presets remain complete records throughout selection. Launching checks injection parameters against the topology again.

For scripts, list presets as JSON and select a returned task ID:

```shell
uv run nika case browse --env dc_clos --failure host_missing_ip --json
uv run nika case browse --env iosxr_simple_bgp --failure bgp_asn_misconfig --json
uv run nika case browse --task-id TASK_ID --output my-case.yaml
uv run nika case run TASK_ID
```

Replace `TASK_ID` with an ID from the listing. Pass the same `--catalog` to subsequent commands when using a custom source. Export refuses to overwrite an existing file and preserves the case's task ID, injection parameters, and ground truth. Use `nika benchmark run --config my-case.yaml` to run the exported case with an agent. In a noninteractive shell, browsing requires `--json` or a filter that identifies exactly one preset. Both browse and run accept `--result-dir` for sessions they start.

The preview and JSON also include the task label accepted by `nika agent run --problem LABEL`. That command uses the agent workflow's default deployment and injection settings; use `--set key=value` to override injection parameters. To run an agent on the exact profile and target selected in the browser, start the case, then use the printed session command:

```shell
uv run nika agent run --session_id SESSION_ID
```

Replace `SESSION_ID` with the ID printed by `nika case run`. IOS-XR execution requires the licensed XRd image even though case discovery and export do not.

## Global conventions

### Sessions and `--session_id`

- **`nika env run`** prints `session_id=…` and writes `runtime/sessions/{session_id}.json`.
- Most commands that operate on a lab accept **`--session_id`** to target a specific session.
- If you omit **`--session_id`** and one session is running, NIKA selects that session. With zero or multiple running sessions, pass `--session_id` or close extra sessions.
- **`nika session close`** undeploys the lab and clears runtime session state (confirmation prompt skippable with `-y` / `--yes`).

### Topology size (`-s` / `--size`)

Same semantics as `nika env run`:

- **Scalable** scenarios (see `TOPO_SIZE` on lab classes under `src/nika/net_env`) require **`-s s`**, **`-s m`**, or **`-s l`**.
- **Non-scalable** scenarios must **omit** `-s`.

This flag is reused on **`nika benchmark run`** and **`nika traffic run`** when a size is required and not already implied by the session.

### Results directory (`--result_dir`)

`--result_dir` chooses the parent folder for session and benchmark artifacts. Default is `results/` at the repository root. You can also set `nika.result_dir` in `config/nika.yaml`. The CLI flag wins over YAML. Relative paths resolve from the repository root (`results/list1` → `<repo>/results/list1/`).

Use a fresh directory for each experiment (agent, model, release split, or ad-hoc YAML). Resume and skip look only inside the directory you pass.

| Command | Layout under `--result_dir` |
|---------|-----------------------------|
| `nika env run` | `{session_id}/` (timestamp-style id) |
| `nika benchmark run SCENARIO --problem …` | `{session_id}/` |
| `nika benchmark run --config …` | `run.json` plus `trials/{task_id}__t01/` (`n_trials=1`) |
| `nika benchmark run --release …` | `run.json` plus `trials/{task_id}__tNN/` (`n_trials` from the release) |

`task_id` is the public case id (see [Task ids](#task-ids)). A trial directory name is `{task_id}__t01`, `{task_id}__t02`, and so on.

```shell
nika env run dc_clos -s s --result_dir results/list1
# → results/list1/20260702-053412-abc123/

nika benchmark run --config benchmark/working/cases.yaml --result_dir results/my-run
# → results/my-run/run.json
# → results/my-run/trials/<task_id>__t01/ …
```

Batch resume only looks at this directory. See [`--resume`](#batch-run-options).

### Agent options

Aligned with `nika agent run`:

- **`-a` / `--agent`**: `byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.codex`, `cli.claude`, `cli.opencode`, `cli.dsh`, `community.sade`, `sdk.claude_sdk`, or `sdk.codex_sdk`.
- **`-p` / `--provider`**: LLM provider for all agents (`openai`, `anthropic`, `deepseek`, `custom`; capabilities differ by agent).
- **`-m` / `--model`**: model id.
- **`-n` / `--max-steps`**: model request budget per phase for sandboxed agents; see [Step limit](../agents/agent-reference.md#step-limit) for what it charges.
- **`-e` / `--reasoning-effort`**: Reasoning effort for BYO agents (`byo.langgraph`, `byo.mcp_agent`, `byo.autogen`), Codex agents (`cli.codex`, `sdk.codex_sdk`), Claude agents (`cli.claude`, `sdk.claude_sdk`), OpenCode (`cli.opencode`), and DeepSeek Harness (`cli.dsh`): `none`, `minimal`, `low`, `medium`, `high`, `xhigh`. `byo.mcp_agent` accepts `none` / `low` / `medium` / `high` only. Defaults to `medium` for these agents.
- **`--base-url`**: inference endpoint (`agent.base_url`), the OpenAI-style API root ending in `/v1` (for example `http://localhost:8000/v1`). Used only with `provider=custom`, where it is required.

`nika eval judge` uses **`-p`** and **`-m`** for the judge only (no agent in that command).

---

## `nika session`

- **`nika session ps [-a]`**: list sessions. Default: running only; **`-a` / `--all`** includes finished sessions. Columns: session id, env id, status, failure count, agent summary.
- **`nika session inspect [--session_id ID] [-c]`**: print the session document as JSON plus a table of `failure_injections`. Pass **`-c` / `--containers`** to also list running lab containers (docker-ps style). Auto-selects when only one session is running.
- **`nika session containers [--session_id ID]`**: list containers in the session lab (CONTAINER ID, NAME, IMAGE, STATUS, NAMES). Auto-selects when only one session is running.
- **`nika session close [--session_id ID] [-y]`**: undeploy the lab, mark failure records ended, and remove the runtime session file. If you omit `--session_id` with one running session, NIKA selects it. **`-y`** skips the confirmation prompt.
- **`nika session wipe [-y]`**: close every running session, stop host flap workers, remove labeled helper containers, and wipe leftover Kathara, Containerlab, and runtime working files.

---

## `nika inspect`

Open a local web UI over a results root: folder tree, filters, merged agent/NIKA timeline, scores, and raw artifacts.

How-to (front-end build, bind host, Vite): [Browse sessions with `nika inspect`](session-inspect.md).

```shell
nika inspect [--result-dir PATH] [--host 127.0.0.1] [--port 7580] [--no-open]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--result-dir` | `nika.result_dir` / `results/` | Results root to scan (session dirs with `run.json`) |
| `--host` | `127.0.0.1` | `127.0.0.1`, `localhost`, `::1`, `0.0.0.0`, or `::` (not a specific NIC IP) |
| `--port` | `7580` | Port to serve on (`0` = OS-assigned). Only one dashboard may use `7580`; pass another port to run a second one alongside it. A busy port is an error |
| `--no-open` | off | Skip opening a browser (always skipped under SSH or WSL) |

---

## `nika env`

- **`nika env list`**: print registered scenario ids.
- **`nika env run NAME [-s s|m|l] [--telemetry KIND] [--traffic PATTERN[,KEY=VALUE...]] [--static-validation|--no-static-validation] [--no-redeploy] [--instance-tag TAG] [--result_dir PATH]`**: deploy one instance, run configured runtime verification, create a session, and print `session_id=…`. Repeat `--telemetry` to add more kinds; [Telemetry](network-scenarios.md#telemetry) lists the supported kinds. `--traffic` adds a background traffic profile, such as `--traffic gravity,load_mbps=4`; see [Background traffic profiles](network-scenarios.md#background-traffic-profiles). Batfish follows `nika.static_validation.enabled` (CLI flags override it for one run). Runtime depth follows `nika.runtime_validation.depth` (default `light`).

  Deploy options for ISP and multi-backend scenarios:

  | Flag | Meaning |
  |------|---------|
  | `--igp isis\|ospf` | Interior gateway protocol for ISP topology scenarios (default `isis`) |
  | `--metric-strategy constant\|routing_cost\|inv_capacity` | Link metric strategy for ISP topology scenarios (default `constant`) |
  | `--constant-metric N` | Metric for the `constant` strategy and fallbacks (default `10`) |
  | `--bgp-mode none\|ibgp_rr\|ebgp` | BGP preset for ISP topology scenarios (default `none`) |
  | `--rpki` / `--no-rpki` | Deprecated for base ISP scenarios. Use the named scenarios `isp_abilene_ebgp_rpki` or `isp_geant_ebgp_rpki` |
  | `--backend kathara\|containerlab` | Lab backend. Required when a scenario supports both; ISP defaults to `kathara` |
  | `--device-profile frr\|iosxr\|routeros\|nokia_srlinux\|sonic` | Router platform. For ISP scenarios, `frr`, `iosxr` and `routeros` run on Kathara and `nokia_srlinux` and `sonic` on Containerlab; the default follows `--backend`. `min3clos` accepts `nokia_srlinux` (default) and `sonic`. `dc_clos`, `campus_lan` and `enterprise_branch` accept `iosxr` and `routeros`. RouterOS supports only size `s` in these three environments. IOS XR supports only size `s` for `dc_clos`, and all sizes for `campus_lan` and `enterprise_branch`. See [SONiC routers](network-scenarios.md#sonic-routers-on-containerlab), [native IOS XR routers](network-scenarios.md#native-ios-xr-routers) and [RouterOS routers](network-scenarios.md#run-other-environments-on-routeros-routers) |
- **`nika env ps`**: list running lab instances (one row per deployed lab). Columns: env id, size, status, age, active session count, endpoint.

---

## `nika failure`

- **`nika failure list`**: injectable problem ids.
- **`nika failure describe PROBLEM`**: print the typed parameter schema (JSON Schema) and an example `nika failure inject … --set …` line.
- **`nika failure inject PROBLEM [PROBLEM …] [--session_id ID] [--set key=value …]`**: inject for a selected running session and write ground truth. Repeat **`--set`** to override injection parameters (see `describe` for valid keys).
- **`nika failure ps [--session_id ID]`**: list persisted failure injection records for one session.

---

## `nika exec`

Run a shell command inside a host container for the selected session-bound lab:

```shell
nika exec [--session_id ID] [--timeout SECONDS] HOST COMMAND…
```

- **`HOST`**: container / pc name in the lab (e.g. `pc1`).
- **`COMMAND`**: passed to the container shell (remaining args are joined with spaces).
- **`--timeout`**: default `10` seconds.

Example: `nika exec --timeout 30 pc1 ping -c 3 10.0.0.2`

Put options before `HOST`. `nika exec` passes every argument after `HOST` to the container command, so a trailing `--timeout 30` becomes a `ping` argument and the timeout stays at 10 seconds.

---

## `nika config`

- **`nika config show [--run-config PATH]`**: validate and print the effective non-secret run configuration. `--run-config` also accepts `NIKA_RUN_CONFIG`; the default path is `config/nika.yaml`.
- **`nika config set KEY=VALUE... [--run-config PATH]`**: overwrite scalar keys in the YAML file in place. Any key shown by `nika config show` works, such as `agent.model` or `benchmark.batch_size`. Comments and other lines stay unchanged; a missing key is added under its section. NIKA parses each value as a YAML scalar (bool, int, null, or string) and validates the file before writing. Edit the YAML file for lists and maps.

The tracked template is `config/nika.example.yaml` (preferred for new setups). Precedence is CLI flags → YAML → built-in defaults. Use `--base-url` / `-m` / `-p` on `nika agent run` and `nika benchmark run` for one-shot overrides; use `nika config set` to persist. Provider API keys stay in the repo-root `.env`. Leftover operational keys in `.env` are ignored at runtime.

Lab deployment and verification timings live under `nika.lab`. MCP client and gateway settings live under `nika.mcp`. The `byo.langgraph` LLM client reads timeout and retry settings from `agent.llm`. See the [run configuration reference](configuration.md) for defaults and constraints.

---

## `nika agent`

- **`nika agent list`**: built-in harnesses (`byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.codex`, `cli.claude`, `cli.opencode`, `cli.dsh`, `community.sade`, `sdk.claude_sdk`, `sdk.codex_sdk`), custom agents from `src/agent/custom/`, and added agents, with their providers and sandbox support, plus LLM providers and reasoning-effort levels.
- **`nika agent add PATH`** / **`nika agent remove ID`**: register an agent project developed outside NIKA from its `nika-agent.yaml`, or unregister it. NIKA copies the project into the agent's sandbox on every run and installs its dependencies there. See [Custom agent registration](../agents/agent-reference.md#custom-agent-registration); an agent in `src/agent/custom/` needs no registration ([Integrate a custom agent](../agents/custom-agents.md)).
- **`nika agent check`**: lists models at the configured LLM endpoint and reports whether it is reachable, accepts the credentials, and serves `agent.model`. Takes `--run-config`, `-p`, `-m`, `--base-url`, and `--json`; exits non-zero when the endpoint is not usable. No tokens are spent.
- **`nika agent run`**: two modes:

  1. **Task mode (recommended):** `--problem LABEL` runs the complete task lifecycle: deploy the lab, inject the fault (using defaults from the benchmark resolver), run the agent, close the session, and write metrics.
  2. **Session mode:** omit `--problem` and run against an already injected session (`nika env run` → `nika failure inject` → `nika agent run`).

  Both modes stream the agent's output. Interactive `nika` commands also print each lifecycle event to stderr as `[event] message (duration)`, such as `[env_start]`, `[failure_injected]`, and `[agent_end]`. The session's `nika.jsonl` stores the same rows, and `nika inspect` shows them with the same text. Batch `nika benchmark run` keeps these events in each trial's `nika.jsonl` and shows only its progress panel.

  ### Task labels

  | Scenario type | Label | Example |
  |---------------|--------|---------|
  | Non-scalable | `{scenario}_{problem}` | `min3clos_link_down` |
  | Scalable | `{scenario}_{size}_{problem}` with size `s`, `m`, or `l` | `dc_clos_s_link_down` |

  Discover pieces with `nika env list` and `nika failure list`.

  | Flag | Mode | Meaning |
  |------|------|---------|
  | `-a` / `--agent` | both | `byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.codex`, `cli.claude`, `cli.opencode`, `cli.dsh`, `community.sade`, `sdk.claude_sdk`, or `sdk.codex_sdk` |
  | `-p` / `--provider` | both | Shared: `openai`, `anthropic`, `deepseek`, or `custom` |
  | `-m` / `--model` | both | model id |
  | `-n` / `--max-steps` | both | Model request budget per phase for sandboxed agents ([Step limit](../agents/agent-reference.md#step-limit)) |
  | `-e` / `--reasoning-effort` | both | Reasoning effort (BYO, Codex, Claude, OpenCode, and DeepSeek Harness agents; default `medium`) |
  | `--base-url` | both | Inference endpoint (`agent.base_url`) |
  | `--role` | both | Diagnosis access role (default `agent.access.role`) |
  | `--run-config PATH` | both | Run config file (default `config/nika.yaml`; also `NIKA_RUN_CONFIG`) |
  | `--sandbox-backend sbx\|e2b` | both | Sandbox runtime for this run (`nika.sandbox.backend`) |
  | `--sandbox-keep-container` | both | Keep the sandbox after the agent exits (debugging) |
  | `--sandbox-cpus N` | both | CPU limit for the sandbox (`nika.sandbox.cpus`) |
  | `--sandbox-memory SIZE` | both | Memory limit for the sandbox, such as `8g` (`nika.sandbox.memory`) |
  | `--sandbox-offline-sdk-wheels` / `--no-sandbox-offline-sdk-wheels` | both | sbx: stage host-cached SDK wheels into the sandbox so SDK and SADE agents skip re-downloading dependencies. Defaults to `nika.sandbox.offline_sdk_wheels` (`true`) |
  | `--sandbox-proxy URL` | both | Upstream proxy for the `sbx` daemon (`nika.sandbox.upstream_proxy`) |
  | `--problem` | task | task label (see above) |
  | `--set key=value` | task | override inject parameters (repeatable) |
  | `--result_dir` | task | results parent directory |
  | `--session_id` | session | target session (mutually exclusive with `--problem`) |

  Examples:

  ```shell
  # Task mode: env → inject → agent → close + metrics
  nika agent run -a byo.langgraph -p openai -m gpt-5-mini \
    --problem dc_clos_s_link_down
  nika agent run -a byo.langgraph -p openai -m gpt-5-mini -n 20 \
    --problem dc_clos_s_link_down --set host_name=client_1_1 --set intf_name=eth0

  # Session mode (manual lab control)
  nika env run dc_clos -s s
  nika failure inject link_down --set host_name=client_1_1 --set intf_name=eth0
  nika agent run -a cli.codex -m gpt-5-mini -e medium
  nika session close -y
  ```

  Manual lab/session commands are documented under **`nika env`**, **`nika failure`**, and **`nika session`** below.

---

## `nika benchmark`

Implements the experiment pipeline: start env → inject → agent → close session → rule-based metrics. Use **`nika eval judge`** / **`nika eval summary`** afterward for LLM judge and CSV aggregation.

### Batch mode

Omit the `SCENARIO` positional argument to run a case matrix. Pass **`--release`** (alias **`-d`**) for a frozen suite or **`--config`** for a YAML file or candidate pool. With neither flag and no `benchmark.release` in `config/nika.yaml`, NIKA runs the candidate pool at `benchmark/working/pool`.

```shell
# Frozen release
nika benchmark releases
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run

# Ad-hoc YAML or full candidate pool
nika benchmark run --config benchmark/working/cases.yaml --result_dir results/my-run
nika benchmark run                              # defaults to benchmark/working/pool
nika benchmark run --config benchmark/working/pool --batch-size 4
```

**Release preflight** checks a release before it runs:

- `nika benchmark run --release …` checks the selected release.
- `nika benchmark releases` lists every release and checks the default one; pass `--all` to check every release.

Preflight checks case counts, scenario/problem registration, and the MCP allowlist, and builds or pulls missing required Docker images. For a release that pins a benchmark engine, preflight lists the tasks on that engine and leaves the images to it, so a passing preflight does not mean the environment images are ready; the engine prepares them when it deploys each lab, and may report an image conflict while it lists tasks, as [Benchmark contracts](../development/benchmark-contracts.md#a-release-manifest) describes. Release 0.2.0's engine cannot build `nika/onos`, which its `sdn_l3_clos` tasks need; [prepare it](../development/benchmark-contracts.md#a-release-manifest) before running those tasks. Deprecated releases are reported and skipped.

### Task ids

Each benchmark case has a public `task_id`. NIKA derives it from scenario, problem, deploy options, and inject params. The same string is the filesystem `case_key`. Long ids keep a readable prefix and a stable hash, so trial directory names stay within 48 characters after appending `__tNN` (`{task_id}__t01`). Use `nika benchmark describe` to see the full parameters.

Use these commands when you need to look up a case or re-run one failed trial without rebuilding `--set` flags by hand:

```shell
nika benchmark list
nika benchmark list --release 0.2.0 --split test
nika benchmark describe dc_clos__link_detach__m__h240c6b1dc30f \
  --release 0.2.0 --split test
nika benchmark run --release 0.2.0 --split test \
  --task-id dc_clos__link_detach__m__h240c6b1dc30f__t01 \
  --result_dir results/one-case
```

| Command | What it does |
|---------|----------------|
| `nika benchmark list` | Without `--release` or `--config`, prints one row per frozen release: version, default split, case count per split, `n_trials`, and status. It reads only the `RELEASE.yaml` manifests and skips preflight. With `--release` (optionally `--split`) or `--config`, prints `SCENARIO`, `PROBLEM`, `DEPLOY`, and `TASK_ID` for each case. Add `--json` for scripts. |
| `nika benchmark describe TASK_ID` | Prints scenario, problem, deploy fields, inject, and `root_causes`. Accepts a case id or a trial dirname; strips `__tNN`. `--oracle` also prints the task's reference diagnosis, the oracle's playbook steps (see [Oracle solver](../benchmarks/oracle-solver.md)). |
| `nika benchmark run --task-id ID` | Batch mode only. Repeatable. A case id runs every trial for that case; `{task_id}__t02` runs that trial slot only. Unknown ids fail before any trial starts; with `--release`, NIKA checks them against the task list of the release's benchmark engine after starting it. Without `--task-id`, a release after `0.2.0` runs its mandatory tasks and skips [optional vendor twins](../benchmarks/benchmark-configuration.md#optional-vendor-twin-tasks). |
| `nika benchmark run --skip-licensed` | `--config` batch mode only. Leaves out rows that need licensed vendor images: IOS XR and RouterOS `device_profile` rows, `iosxr_simple_bgp`, `routeros_simple_bgp`. Without it, a run that needs a missing licensed image stops before any lab starts and lists the affected rows. |
| `nika benchmark run --device-profile NAME` | `--config` batch mode only. Repeatable. Runs only rows of these router platforms (`frr`, `nokia_srlinux`, `sonic`, `iosxr`, `routeros`); an explicit `device_profile` takes precedence. Otherwise Containerlab rows count as `nokia_srlinux`, and other rows use the environment's uniquely declared native platform, with `frr` as the fallback. For example, `routeros_simple_bgp` rows count as `routeros` without the field. |

### Run layout and artifacts

Release runs expand each case to `defaults.n_trials` trials under `{result_dir}/trials/{task_id}__tNN/`. Ad-hoc `--config` uses the same layout with `n_trials=1`.

For batch `--config` or `--release`, `--result_dir` is the run root (see [Results directory](#results-directory---result_dir)). Resume and skip inspect only that directory.

Release runs write `run.json` (and legacy `benchmark_job.json`) plus `RELEASE.lock.json` under `--result_dir`. Ad-hoc `--config` runs write `run.json` only. NIKA writes these files after you confirm the plan. Each trial `run.json` is stamped with `benchmark_id` / `benchmark_version` / `benchmark_split` / `nika_git_commit` / `scoring_id` / `trial_id` / `outcome`. Live progress of release and ad-hoc runs is under `runtime/benchmark_runs/{run_id}.json`.

The result-dir `run.json` records the run identity: `agent_type`, `model`, `llm_provider`, `max_steps`, `max_tokens`, `reasoning_effort`, `agent_timeout_sec`, `access_role`, `n_trials`, `case_timeout_sec`, `official`, and the release `benchmark_id` / `version` / `split`. A resume with a different value for any of these fails before the plan prints; use a new `--result_dir` instead. Each resume from a different git commit appends an entry to `nika_git_history`. The file also records `schema_version` and a `provenance` block (NIKA version, benchmark engine and its API version, and host Docker and kernel versions); a resume with different provenance appends an entry to `provenance_history`.

After a `--case-timeout` or a nonzero exit from a spawned trial worker, NIKA records the worker's exit code, signal number, and last logged error when available in `worker-crashes/<trial-id>.json` under the run directory. A successful retry leaves the previous report in place. See [Trial timeouts and worker exits](#trial-timeouts-and-worker-exits).

### Console output

`nika benchmark run` first prints a compact **Plan** with **Done** / **Pending** label lists (no full paths) and asks for confirmation. The plan shows run counts plus **cases × trials/case**; progress is over flattened runs.

**`--output-mode human`** (default) opens a Rich Live dashboard on the **alternate screen**: a fixed-height job panel (progress, scores, `trials/s` / `req/s`, token min/avg/max) and one fixed-height session box per running trial, whose trajectory scrolls inside the box. Width resize clears the surface; height-only resize does not.

On a TTY in human mode, the run also starts a background `nika inspect` server for the same `--result_dir`. The job panel shows a clickable URL on the right of the `agent=… model=… cases×trials` line (OSC-8 hyperlink; open it in Windows when running under WSL).

**`--output-mode agent`** keeps the same plan and progress events as plain lines (`→ start`, `phase`, `✓ done` / `✗ fail` with scores). No Live dashboard, no alt-screen, and no auto-started inspect server. Use this when another agent or script consumes the console.

Python library warnings are buffered and printed once afterward (Rich **Warnings** panel in human mode; plain `Warnings:` lines in agent mode). After the run you get the summary tables, an inspect URL (or `nika inspect --result-dir …` hint), and Warnings if any.

| Flag | Effect |
|------|--------|
| `-y` / `--yes` | Skip the confirmation prompt (also skipped when stdin is not a TTY) |
| `-v` / `--verbose` | Full plan lists plus per-trial skip/clean/running lines |
| `--output-mode human\|agent` | Human Live dashboard (default) or agent plain key logs |

### Batch run options

**`--resume` / `--no-resume`** follows `benchmark.resume` in the active run configuration when neither flag is set. The shipped configuration enables resume. Pass `--resume` explicitly to preserve completed trials (except [trials eligible for `infra_error` rerun](#rerun-infra-error-trials)).

| `--resume` | `--no-resume` |
|------------|---------------|
| Skip complete `success` and `agent_failed` trials, subject to the exception below. | Delete and rerun only the trials selected by the current command. |
| Delete and re-run `endpoint_failed` and `infra_failed` trials | |
| Attempt to rebuild missing metrics for eligible finished trials. | |
| Restore a missing outcome for eligible finished trials. | |
| Delete and rerun incomplete or `running` trials, including trials with unrecoverable metrics. | |

See [`trials.py`](../../src/nika/workflows/benchmark/trials.py) for the exact artifact and log checks for recovery.

NIKA uses the recorded engine to clean up its trials. If cleanup fails, NIKA keeps the trial directory and prints its ID. Restore a missing engine image or recover the unreadable engine provenance record (`<result_dir>/run.json` or its legacy counterpart `benchmark_job.json`) from the original run, then resume.

<a id="rerun-infra-error-trials"></a>

**Rerun trials with `infra_error`.** If the plan lists a trial as **Done** and `<result_dir>/trials/<trial-id>/run.json` records `score_status=infra_error`, confirming the plan clears and reruns that trial when another selected trial is pending. Each `--retry-passes` pass applies the same rule: it clears and reruns such a trial when another selected trial is still pending after the previous pass. If no selected trial is pending, rerun only that trial. The rerun deletes the trial's existing artifacts, and the new attempt's results and metrics replace them. A release with an engine pin scores the new attempt with that engine. Every other run, including a release without an engine pin, uses the installed NIKA scorer, which can differ from the code that scored the original attempt. Rerun the original command with the same `--result_dir` and `--no-resume --task-id <trial-id>`, replacing any previous resume flag and task selectors. A trial with `outcome=infra_failed` is pending and an ordinary `--resume` retries it.

Scoped to the current `--result_dir` only.

**`--batch-size`**: max concurrent light trials (default `1`). Sliding window. Parallel groups and timeouts use spawn processes. Batch mode only.

**`--heavy-batch-size`**: max concurrent heavy trials, meaning Containerlab, k8s/llmd/XRd, and topo_size `l` (default `1`). Heavy and light trials never overlap. With `1`, each heavy trial runs alone on the host. When a heavy trial reaches the front of the queue, NIKA stops starting light trials until the running ones finish, so heavy trials do not wait behind the whole light backlog. While heavy trials run, NIKA fills free heavy slots with later heavy trials in the queue. Example: `--batch-size 8 --heavy-batch-size 4`. Batch mode only.

| Flag | Configured default | Behavior |
|------|--------------------|----------|
| `--case-timeout SECONDS` | `benchmark.case_timeout_sec` | Batch only. The wall-clock limit starts with the trial worker and includes environment setup in the worker. Initial Firecracker image builds happen before workers start and fall outside the limit. `0` disables the timeout. At expiry, NIKA sends SIGTERM, gives the worker up to 60 seconds to clean up, then sends SIGKILL if it is still running. |
| `--retry-passes N` | `benchmark.retry_passes` | Run up to `N` retry passes after the first pass. A positive `N` overrides `--abort-on-error`. Retries stop when no selected trials remain pending or a retry pass does not reduce the pending count. See [which `infra_error` trials a retry pass replaces](#rerun-infra-error-trials). |

Run `nika config show` to see the active defaults. Pass the same `--run-config PATH` if you use one for the benchmark run.

**Inner no-response timeout**: `nika.mcp.read_timeout_sec` in `config/nika.yaml` (default **120**). Hung MCP calls fail on that timer, not the full case budget. Lab `exec` stays ~10s. `max_steps` is a model request budget per phase, not a wall-time limit. `agent.timeout_sec` (default **1800**; `0` disables) caps wall time for the whole agent run, for every agent type. NIKA then stops the agent and cleans up its sandbox before the case budget kills the trial worker.

**`--continue-on-error` / `--abort-on-error`**: after a trial error, either keep going (summarize at the end) or stop. The flag acts on errors that reach the batch runner: a setup failure before readiness, a retryable `endpoint_failed` or `infra_failed` outcome, or a `--case-timeout` watchdog timeout or nonzero exit of the trial worker, even when NIKA saves the trial as `agent_failed`. When the worker records `agent_failed` and returns normally, the batch continues. Official `--release` defaults to continue; ad-hoc `--config` uses `benchmark.continue_on_error`. On abort, NIKA sends SIGTERM to trials still running, gives them the same 60-second cleanup window, and undeploys any session left under the run. See the [resume rules](#batch-run-options).

**`--session-tag TAG`** (`benchmark.session_tag`): embed `TAG` in each session id (`YYYYMMDD-HHMMSS-TAG-{hex}`).

**`--role ROLE`**, **`--run-config PATH`**: same as on `nika agent run`. `--run-config` also sets the config that spawned trial workers load. A release run uses the release's access policy and stops if the role selects a different one.

```bash
nika benchmark run --config benchmark/working/cases.yaml --batch-size 4 --retry-passes 2 --result_dir results/my-run
```

#### Trial timeouts and worker exits

For batch trials that run in spawned workers, check the console error to see whether `--case-timeout` expired. For exit details, inspect the [worker exit report](#run-layout-and-artifacts).

NIKA reports a timeout or nonzero worker exit as a trial error even when the saved outcome is `success`. With `--abort-on-error` in effect, that error can stop the batch and cancel other in-flight trials. When `Ctrl+C` or a batch abort stops an in-flight worker, NIKA skips exit classification and crash-report writing. Incomplete interrupted trials remain eligible for retry under the [resume rules above](#batch-run-options).

Check `outcome` in the trial's `run.json` and use the table below to decide whether to run `--resume`. If the trial stopped before setup completed and has no saved outcome or `outcome=error`, run `--resume` to rerun it. The [benchmark contract](../development/benchmark-contracts.md#counted-agent-failures) describes which failures count against the agent.

See [Summary report output](#nika-eval-summary-report-output) for how the headline average accounts for ungraded and missing trials.

| Outcome | Meaning & scoring | Next action |
|---------|-------------------|-------------|
| `success` | NIKA recorded a valid submission and any schedule finished without errors. Check `score_status` for grading. `score_status=grading_error` leaves scores `null`. | `--resume` skips complete trials, including those with a grading error, and can rebuild missing metrics when eligible. See [Batch run options](#batch-run-options). |
| `agent_failed` | NIKA can record this when a trial finishes without a valid submission and the logs show agent activity. A missing submission alone is insufficient; see the [counted agent failures](../development/benchmark-contracts.md#counted-agent-failures). `score_status=no_submission` scores `0.0`. `score_status=infra_error` leaves scores `null` because of infrastructure evidence. | Check `score_status` to interpret the result. See [Rerun trials with `infra_error`](#rerun-infra-error-trials) for when those trials can be rerun. |
| `endpoint_failed` | A logged or inferred model endpoint failure, including a worker that exited on a signal while its trace ends inside a model call. Without a logged endpoint failure, a worker stopped by `--case-timeout` is `endpoint_failed` only if model calls also took at least 80% of the agent's wall time. The trial stays ungraded until resolved. | Rerun with `--resume`. |
| `infra_failed` | An infrastructure failure or a worker exit with no agent or endpoint cause, including after the agent starts. The trial stays ungraded until resolved. | Fix the cause, then rerun with `--resume`. If the fix changes the run identity, such as `max_tokens`, start a new run with a new `--result_dir`. |

For the exact finalization and classification rules, see [`run.py`](../../src/nika/workflows/benchmark/run.py) and [`outcomes.py`](../../src/nika/workflows/benchmark/outcomes.py).

### Generate and select candidate cases

- **`nika benchmark generate [--output DIR]`**: write the executable candidate pool (default `benchmark/working/pool`) and print how many candidate files and inject options it produced.
- **`nika benchmark generate --validated-only`**: keep IOS XR and RouterOS cases only for cells that `validate-profiles` recorded as validated.
- **`nika benchmark validate-profiles [--list] [--native-only] [--environment ENV] [--device-profile P] [--failure F] [--limit N] [--rerun]`**: run one case per (environment, device profile, failure) cell end to end and record the result in `benchmark/working/validation/device_profiles.yaml`. Heavy: cells run one at a time under `/tmp/nika-heavy-lab.lock`.
- **`nika benchmark select [--pool DIR] [--output PATH] [--seed N] [--skip-audit]`**: pick a compact case subset from the audited pool (default output `benchmark/working/cases.yaml`, seed `42`). `--skip-audit` bypasses the pool audit gate; avoid it for release candidates.

### Freeze a release

**`nika benchmark freeze --version VERSION --source DIRECTORY [--admission PATH]`** copies validated `dev.yaml` and `test.yaml` into `benchmark/releases/VERSION/`. It refuses to overwrite an existing destination.

Freeze needs an [admission receipt](../../GLOSSARY.md#benchmarks) for both splits, read from `admission.json` in `--source` unless you pass `--admission`. Run it from the clean commit the receipt records, with the receipt's images present locally. Freeze stops without creating the release when the receipt is missing or does not match; see [Prepare Dev and Test splits](../benchmarks/benchmark-configuration.md#prepare-dev-and-test-splits).

### Migrate root causes

**`nika benchmark migrate --input PATH --output PATH --report PATH [--allow-unresolved]`**: read a YAML case matrix with a top-level `cases` field, derive `root_causes` from injection parameters and topology, write the result to `--output`, and write unresolved cases to `--report`. All three paths are required. The command writes unresolved rows and exits with status 1 unless `--allow-unresolved` is set. Do not pass a release `RELEASE.yaml` manifest. Working-matrix and release generation already materialize these labels. See [root-cause ground truth and scoring](../benchmarks/root-cause-evaluation.md).

### YAML case fields

| Field | Meaning |
|-------|---------|
| `problem` | Problem id (same as `nika failure inject`) |
| `scenario` | Scenario id (same as `nika env run`) |
| `topo_size` | Size `s`, `m`, or `l`; **null/empty** for scenarios without sizes |
| `inject` | Map of `--set key=value` pairs passed to `nika failure inject` |
| `root_causes` | Materialized diagnoses (`resource` + `fault_type`); `resource_id` is derived on submit and scoring; see [root-cause ground truth and scoring](../benchmarks/root-cause-evaluation.md) |

Benchmark exposes `-a`, `-p`, `-m`, `-n`, and `-e`. See [Step limit](../agents/agent-reference.md#step-limit) for what `-n` limits. `-e` (`--reasoning-effort`) overrides `agent.reasoning_effort` from `config/nika.yaml` and accepts the same values as `nika agent run -e`.

### Single-case mode

Pass **`SCENARIO`** as the first positional argument (like `nika env run NAME`), plus **`--problem`** and every inject parameter as `--set key=value`. Single-case mode rejects a run with missing inject parameters:

```shell
nika benchmark run dc_clos --problem bgp_asn_misconfig -s s \
  --set host_name=spine_1 \
  -a byo.langgraph -p openai -m gpt-5-mini -n 20
nika eval judge -p openai -m gpt-5-mini --result_dir results/
nika eval summary --result_dir results/
```

- **`-s` / `--size`**: required only when `SCENARIO` is scalable.
- Each benchmark case gets its own lab; the lab is torn down when the session closes (before metrics).
- LLM judge and CSV summary are separate `nika eval` steps, not part of `benchmark run`.

---

## `nika eval`

Eval commands operate on **closed** sessions only. After a benchmark run (or a manual `nika session close`), use eval for post-hoc scoring:

- **`nika eval metrics [--session_id ID] [--result_dir PATH]`** overwrites `eval_metrics.json` for the selected closed sessions. With only `--result_dir`, it processes every closed session under that directory. See [Run offline eval](../benchmarks/root-cause-evaluation.md#run-offline-eval) for scorer selection and engine image requirements.
- **`nika eval judge -p PROVIDER -m MODEL [--session_id ID] [--result_dir PATH]`**: LLM judge → `llm_judge.json`. With `--result_dir` and no `--session_id`, judges every closed session under that directory.
- **`nika eval summary [filters] [-o PATH] [--result_dir PATH]`**: scan finished sessions, write one CSV, and print a visual summary to the terminal. See [report output](#nika-eval-summary-report-output).
- **`nika eval clean [-y] [--force]`**: delete historical artifacts under `results/`, runtime session JSON files, and the SQLite index at `runtime/sessions.db`. Refuses when running sessions exist unless **`--force`** is passed.

Typical post-benchmark flow:

```shell
nika benchmark run --config benchmark/working/cases.yaml --result_dir results/my_run
nika eval judge -p openai -m gpt-5-mini --result_dir results/my_run   # optional
nika eval summary --result_dir results/my_run
```

### `nika eval summary` filters

All filters are optional and repeatable. Omit filters to include every finished session that has the required artifacts.

| Option | Meaning |
|--------|---------|
| `-o` / `--output` | Output CSV path (default: `{result_dir}/0_summary/evaluation_summary.csv`) |
| `--result_dir` | Results parent directory to scan (default: `results/` or `nika.result_dir`) |
| `-p` / `--problem` | Root-cause / problem id (e.g. `link_down`) |
| `-e` / `--env` | Scenario / net env (e.g. `dc_clos`) |
| `-d` / `--failure-domain` | Failure domain such as `link_interface` |
| `--session_id` | Specific session id |
| `-a` / `--agent` | Agent type |
| `--model` | Agent model id |

Each finished session directory should contain at least `run.json`, `ground_truth.json`, and `eval_metrics.json`. `llm_judge.json` is optional and merged when present.

### `nika eval summary` report output

After writing the CSV, the command prints headline scores, run health, a fault-vs-healthy split, per-dimension breakdowns, and the most frequent RCA confusions.

| Option | Meaning |
|--------|---------|
| `--report` / `--no-report` | Print the terminal report (default: on). `--no-report` restores CSV-only output for CI |
| `-g` / `--group-by` | Breakdown dimension, repeatable: `domain`, `env`, `problem`, `size` (default: all four) |
| `--metric` | Metric used to sort rows and draw bars: `rca_f1` (default), `localization_f1`, `detection_score` |
| `--top` | Max rows per breakdown table; `0` shows all (default: 15) |
| `--json` | Also write the report aggregates to this JSON path |

For releases `0.1.0` and `0.2.0`, an unfiltered report and a package built from the same complete run use the same headline means. For later releases, an unfiltered `nika eval summary` uses the recorded full split count—including omitted optional vendor twins—so unrun twin slots can lower its headline means even when every mandatory trial is complete; by contrast, the automatic end-of-run report from `nika benchmark run` uses the active launch's full task grid, which excludes vendor twins on a default mandatory launch. Leaderboard packages average eligible core and healthy tasks and report vendor twins separately, so use the packed submission's metrics for the official leaderboard score. See the [leaderboard aggregation rules](../benchmarks/root-cause-evaluation.md#aggregate-leaderboard-and-nika-eval-summary).

When you compare against the raw CSV:

- Only `scored` trials contribute their real values. Other statuses contribute `0` to the primary mean over `case_count × n_trials`.
- Missing trials count as `0`. Filters switch the denominator to the selected session count.
- Healthy controls report `detection_score` separately. Breakdown tables cover fault cases only.
- The report prints `submission_rate` with conditional means over the `scored` subset.

The same report prints automatically when `nika benchmark run` finishes.

---

## `nika leaderboard`

Pack, validate, and open GitHub (scores) + Hugging Face (trajectories) PRs from an official release run. See the [leaderboard submission guide](../benchmarks/leaderboard-submission.md).

```shell
nika leaderboard template -o results/my-run/submission
# edit metadata.yaml + README.md
nika leaderboard submit --result_dir results/my-run \
  --submission results/my-run/submission
```

`submit` packs `{result_dir}/{YYYYMMDD}_{slug}/` plus sibling `{YYYYMMDD}_{slug}_trajectories/`, validates both (unless `--skip-validate`), then opens PRs. Pack or validate failures exit before any remote submit. Requires authenticated [`gh`](https://cli.github.com/) and `HF_TOKEN`. Scores PR target: `sands-lab/nika-leaderboard` (`--repo`). Trajectories dataset PR: `nika-bench/nika-trajectories` (`--traj-repo`). Use `--skip-github` / `--skip-trajectories` to submit only one side.

| Flag | Meaning |
|------|---------|
| `--submission DIR` | Directory with the edited `metadata.yaml` and `README.md` from `template` |
| `--name TEXT`, `--authors TEXT`, `--email TEXT` | Instead of `--submission`: entry name, authors, and contact email, from which `submit` generates the metadata and README. Give all three. With `--submission`, set the contact email in `info.email` |
| `--out DIR` | Scores package directory (default `{result_dir}/{YYYYMMDD}_{slug}/`); trajectories go to a sibling `{name}_trajectories/` |
| `--draft` | Open the GitHub PR as a draft |
| `--title TEXT` | GitHub PR title (default `Add submission <package>`) |
| `--body TEXT` | Replace the generated GitHub PR summary. NIKA appends the [submission rules](../benchmarks/leaderboard-submission.md#submission-rules) notice. |
| `--release-source local` | Check against this checkout's release files instead of the official release; for offline checks only |

`nika leaderboard validate PACKAGE` checks a packed scores package, as leaderboard CI does, and exits with status 1 when it finds errors. `--format json` or `--format markdown` prints the full report, with an error code, cause, and fix for each finding, to stdout. See [validation errors](../benchmarks/leaderboard-submission.md#validation-errors).

---

## `nika observability`

Record benchmark progress and lab CPU and memory per session, and view them in Grafana. While monitoring is on, every deployed environment and benchmark run is recorded. How-to and queries: [Monitor benchmarks and lab resources](resource-monitoring.md).

```shell
nika observability on              # start Grafana (127.0.0.1:3000), Prometheus, cAdvisor, node exporter
nika observability status          # services, settings, live run links
nika observability links [--result-dir DIR]   # dashboard links of benchmark runs
nika observability share --result-dir DIR    # open a new link for an existing run
nika observability unshare RUN_ID  # revoke a run's dashboard link
nika observability off [--purge]   # stop, close run links; --purge also deletes history
```

With `nika.metrics.share.enabled`, every benchmark run gets a public dashboard link; see [share a run's dashboard](resource-monitoring.md#share-a-runs-dashboard).

## `nika remote`

Optional control plane for splitting the agent host from the lab host. See [remote lab execution](remote.md).

- **`nika remote serve [--host 0.0.0.0] [-p 8700]`**: run the lab-host daemon. Every request except `GET /health` must carry the lab host's token in the `NIKA-Remote-Token` header; the CLI sends it from `NIKA_REMOTE_TOKEN`. See [token setup](remote.md#set-up-the-remote-lab-host).
- **`nika remote health [--url URL]`**: probe `/health` (uses `nika.remote.url` from YAML when `--url` is omitted).

When `nika.remote.enabled` and `nika.remote.url` are set in `config/nika.yaml` on the agent host, `env` / `failure` / `agent` / `session` lab ops forward to the daemon transparently.

## `nika engine`

A release whose manifest pins a benchmark engine runs on a container selected by its `engine` block. NIKA builds `engine.tag` from a Git tag or commit unless the manifest supplies an available `engine.image`. `nika benchmark run --release` resolves the image, builds it when needed, and starts the container itself; see [benchmark release contracts](../development/benchmark-contracts.md#b-lifecycle-protocol).

- **`nika engine build <ref>`**: build the benchmark engine image of a Git tag or commit ahead of a run. NIKA prints the local image name.

---

## `nika traffic`

Requires a deployed lab. By default the **current session** supplies the deployed lab name and size. Select a session with **`--session_id`** when several are running, or override with **`--lab`** (and **`-s`** when the scenario needs a size).

- **`nika traffic list`**: supported **`TYPE`** values for `run` (`burst`, `matrix-replay`, `od`, `web`).
- **`nika traffic fetch sndlib --topo NAME [--force]`**: fetch dynamic SNDlib traffic.
- **`nika traffic run TYPE …`**: start traffic; options depend on **`TYPE`**.

### Foreground vs background (`--background`)

| TYPE | `--no-background` (default) | `--background` |
|------|------------------------------|------------------|
| `od` | Run iperf3 clients synchronously; print JSON summaries to stdout | Start iperf3 in the background inside the lab; print a short JSON list of flow labels |
| `matrix-replay` | Replay each traffic-matrix interval synchronously | Start each interval in the background, wait `duration_sec`, then next |
| `web` | Block until interrupted or finished (`--no-loop`) | Not supported: web load blocks this CLI |
| `burst` | Run the synchronized flows, then print a JSON event | Ignored: `burst` always runs in the foreground |

### `nika traffic fetch sndlib`

```shell
nika traffic fetch sndlib --topo abilene [--force]
```

Normalize/download dynamic traffic into `.nika_cache/sndlib/traffic/<topo>/` and print `traffic_cache=<path>`. `--topo` is required and names the SNDlib topology (for example `abilene` or `geant`). `--force` overwrites an existing normalized cache. `sndlib` is the only supported `SOURCE`. Requires a known adapter/URL or a hand-written normalized cache.

### `nika traffic run od`

OD-matrix iperf3 using `ODFLowGenerator`.

**Exactly one** traffic pattern:

1. **`--od-json PATH`**: JSON object `{ "src_host": { "dst_host": <rate>, ... }, ... }` (rates match `--unit`).
2. **`--mesh-mbps N`**: every ordered pair of distinct hosts in the scenario at `N` Mbit/s (with `--unit M`).
3. **`--all-to-host H --mbps N`**: every host except `H` sends to `H` at `N` Mbit/s (same pattern as incast / load-amplification examples).

Shared iperf tuning:

- **`--interval`**: iperf `-t` duration (seconds).
- **`--unit`**: `K` or `M` (bitrate suffix for matrix values).
- **`--udp` / `--no-udp`**
- **`--server-args`**, **`--client-args`**: extra iperf3 arguments.

### `nika traffic run matrix-replay`

Replay an ISP PoP-to-PoP traffic matrix (SNDlib static demands or a measured dynamic series) on ISP stub hosts (`pc_<router>`). Deploy an SNDlib `isp_<topology>` or named ISP special (`nika env run isp_abilene`, …); those labs attach stubs. Choose the matrix with **`--mode demands|dynamic`** (default `demands`) and optional **`--scale`**. Intervals play **in order**. Use **`--max-intervals N`** for smoke tests.

### `nika traffic run burst`

Synchronized, deterministic UDP or TCP incast with iperf3: every source starts at the same instant and sends to one destination.

```shell
nika traffic run burst --sources pc1,pc2,pc3 --destination pc4 --rate 50M --duration 10
```

| Flag | Default | Meaning |
|------|---------|---------|
| `--sources A,B,…` | required | Comma-separated source node names |
| `--destination NODE` | required | Destination node name or address |
| `--protocol udp\|tcp` | `udp` | Transport |
| `--rate RATE` | `10M` | Per-source iperf3 rate |
| `--packet-size BYTES` | `1200` | Packet or write size; must be positive |
| `--duration SECONDS` | `10` | Flow duration; must be positive |
| `--synchronized-start TS` | `0` | Unix start timestamp; `0` picks the next second |
| `--seed N` | `42` | Seed for deterministic flow parameters |

### `nika traffic run web`

Uses `WebBrowsingTrafficGenerator` (ApacheBench against `web_urls`). Only scenarios that define web servers and URLs are valid.

Options:

- **`--request-delay-min`**, **`--request-delay-max`**
- **`--pages-min`**, **`--pages-max`**
- **`--no-loop`**: one browsing session per client host then exit

---

## Helpful paths

- Runtime sessions: `runtime/sessions/*.json` (cleared when a session is finished)
- Eval summary CSV default: `results/0_summary/evaluation_summary.csv`
- Benchmark data: `benchmark/*.yaml` under the repo root
