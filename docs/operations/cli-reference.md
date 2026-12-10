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
```

See [Batch mode](#batch-mode) for benchmark examples and [`--resume`](#batch-run-options) for retry options.

### Agent options

Aligned with `nika agent run`:

- **`-a` / `--agent`**: `byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.codex`, `cli.claude`, `cli.opencode`, `cli.dsh`, `community.sade`, `sdk.claude_sdk`, or `sdk.codex_sdk`.
- **`-p` / `--provider`**: LLM provider for all agents (`openai`, `anthropic`, `deepseek`, `custom`; capabilities differ by agent).
- **`-m` / `--model`**: model id.
- **`-n` / `--max-steps`**: max LLM turns per phase (every agent).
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
- **`nika env run NAME [-s s|m|l] [--telemetry KIND] [--traffic PATTERN[,KEY=VALUE...]] [--static-validation|--no-static-validation] [--no-redeploy] [--instance-tag TAG] [--result_dir PATH]`**: deploy one instance, run configured runtime verification, create a session, and print `session_id=…`. Repeat `--telemetry` for each [telemetry kind](network-scenarios.md#telemetry) to enable. `--traffic` adds a background traffic profile, such as `--traffic gravity,load_mbps=4`; see [Background traffic profiles](network-scenarios.md#background-traffic-profiles). Batfish follows `nika.static_validation.enabled` (CLI flags override it for one run). Runtime depth follows `nika.runtime_validation.depth` (default `light`).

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
  | `-n` / `--max-steps` | both | Max LLM turns per phase (every agent) |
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

Omit the `SCENARIO` positional argument to run a task matrix. Pass **`--release`** (alias **`-d`**) for a benchmark release or **`--config`** for a YAML file or candidate pool. With neither flag and no `benchmark.release` in `config/nika.yaml`, NIKA runs the candidate pool at `benchmark/working/pool`.

```shell
# Benchmark release
nika benchmark releases
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run

# Selected ad-hoc YAML
nika benchmark run --config benchmark/working/cases.yaml --result_dir results/my-adhoc-run
```

On a native host, running the full working pool requires the licensed IOS XR and RouterOS images. See [Prepare vendor images](installation.md#prepare-vendor-images) for installation. Add `--skip-licensed` to run only rows that use openly available images.

```shell
nika benchmark run --config benchmark/working/pool --skip-licensed --result_dir results/my-open-pool
nika benchmark run --config benchmark/working/pool --batch-size 4 --result_dir results/my-full-pool
```

**Release preflight**: `nika benchmark run --release …` checks the selected release. `nika benchmark releases` lists every release but checks only the default release (`0.2.0`); pass `--all` to check every release. Preflight checks case counts, scenario/problem registration, MCP allowlist, and required Docker images. Missing images are built or pulled through the ordinary deployment path. Deprecated releases are reported and skipped.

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
| `nika benchmark list` | Without `--release` or `--config`, prints one row per benchmark release: version, default split, task count per split, `n_trials`, and status. It reads only the `RELEASE.yaml` manifests and skips preflight. With `--release` (optionally `--split`) or `--config`, prints `SCENARIO`, `PROBLEM`, `DEPLOY`, and `TASK_ID` for each task. Add `--json` for scripts. |
| `nika benchmark describe TASK_ID` | Prints scenario, problem, deploy fields, inject, and `root_causes`. Accepts a case id or a trial dirname; strips `__tNN`. `--oracle` also prints the task's reference diagnosis, the oracle's playbook steps (see [Oracle solver](../benchmarks/oracle-solver.md)). |
| `nika benchmark run --task-id ID` | Batch mode only. Repeatable. A case id runs every trial for that case; `{task_id}__t02` runs that trial slot only. Unknown ids fail before any trial starts; with `--release`, NIKA checks them against the task list of the release's benchmark engine after starting it. |
| `nika benchmark run --skip-licensed` | `--config` batch mode only. Leaves out rows that need licensed vendor images: IOS XR and RouterOS `device_profile` rows, `iosxr_simple_bgp`, `routeros_simple_bgp`. Without it, a run that needs a missing licensed image stops before any lab starts and lists the affected rows. |
| `nika benchmark run --device-profile NAME` | `--config` batch mode only. Repeatable. Runs only rows of these router platforms (`frr`, `nokia_srlinux`, `sonic`, `iosxr`, `routeros`); an explicit `device_profile` takes precedence. Otherwise Containerlab rows count as `nokia_srlinux`, and other rows use the environment's uniquely declared native platform, with `frr` as the fallback. For example, `routeros_simple_bgp` rows count as `routeros` without the field. |

### Run layout and artifacts

Release runs expand each case to `defaults.n_trials` trials under `{result_dir}/trials/{task_id}__tNN/`. Ad-hoc `--config` uses the same layout with `n_trials=1`.

For batch `--config` or `--release`, `--result_dir` is the run root (see [Results directory](#results-directory---result_dir)). Resume and skip inspect only that directory.

Release runs write `run.json`, its legacy copy `benchmark_job.json`, and `RELEASE.lock.json`, a compact record of the release and run identity. Ad-hoc `--config` runs write `run.json` only. NIKA writes these files under `--result_dir` after you confirm the plan. Each release trial's `run.json` records `benchmark_id`, `benchmark_version`, `benchmark_split`, `nika_git_commit`, `scoring_id`, `trial_id`, `trial_index`, and `outcome`.

Live progress for release and ad-hoc runs is at `runtime/benchmark_runs/{run_id}.json` under NIKA's state directory. By default, linked Git worktrees share the main checkout's state directory. Set `NIKA_STATE_DIR` to an absolute path to change it.

The result-dir `run.json` records the run identity: `agent_type`, `model`, `llm_provider`, `max_steps`, `max_tokens`, `reasoning_effort`, `agent_timeout_sec`, `access_role`, `n_trials`, `case_timeout_sec`, `official`, and the release `benchmark_id` / `version` / `split`. A resume with a different value for any of these fails before the plan prints; use a new `--result_dir` instead. Each resume from a different git commit appends an entry to `nika_git_history`. The file also records `schema_version` and a `provenance` block (NIKA version, benchmark engine and its API version, and host Docker and kernel versions); a resume with different provenance appends an entry to `provenance_history`.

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

| Option | Default | Effect |
| --- | --- | --- |
| `--resume` / `--no-resume` | `benchmark.resume` (`true`) | Reuse completed slots or replace the selected slots in the current `--result_dir`. See [Resume and replace trials](#resume-and-replace-trials). |
| `--batch-size N` | `benchmark.batch_size` (`1`) | Cap concurrent light trials. In Firecracker mode, this is the cap for all trials. With `huge_pages: true`, available huge-page memory can limit concurrency further. |
| `--heavy-batch-size N` | `benchmark.heavy_batch_size` (`1`) | Cap concurrent heavy trials in native runs. See [Native trial scheduling](#native-trial-scheduling). |
| `--case-timeout SECONDS` | `benchmark.case_timeout_sec` (`2400`) | Stop a trial worker when its wall-clock budget expires. `0` disables the watchdog. |
| `--continue-on-error` / `--abort-on-error` | Continue for `--release`. Ad-hoc runs use `benchmark.continue_on_error` (`false`). | Continue or stop when a trial error reaches the batch runner. Use `--abort-on-error --retry-passes 0` to stop even when retries are configured. |
| `--retry-passes N` | `benchmark.retry_passes` (`0`) | Retry incomplete slots up to `N` times, including `endpoint_failed` and `infra_failed`. A positive value enables continue-on-error. Stops early when a retry pass does not reduce the number of incomplete slots. |
| `--role ROLE`, `--run-config PATH` | Same as `nika agent run` | Select the access role and run configuration. Spawned workers load the same run configuration. A release run stops if the role selects a policy that differs from the release's policy. |

```bash
nika benchmark run --config benchmark/working/cases.yaml --batch-size 4 --retry-passes 2 --result_dir results/my-adhoc-retry-run
```

#### Resume and replace trials

`--resume` keeps completed `success` and `agent_failed` slots and attempts to repair missing metrics or outcomes in place. It replaces incomplete, `running`, `endpoint_failed`, and `infra_failed` slots. It clears completed `score_status=infra_error` slots only when another selected trial is pending at preflight.

`--no-resume` deletes and replaces every selected slot. Narrow the selection with `--task-id`. Ad-hoc batches also support `--device-profile` and `--skip-licensed`.

If NIKA cannot stop a session through its recorded engine, it retains the slot and skips the rerun. Read the `retaining trial slot` warning for the affected path, session ID, and cleanup error. If the engine image is unavailable, restore the original image and verify its ID using the [offline regrading instructions](../benchmarks/root-cause-evaluation.md#regrade-a-saved-submission). If the run-level provenance is unreadable, restore the original run record. After resolving the cleanup error, repeat the original command with the same `--result_dir`, trial selectors, and retry mode. For a forced retry of an isolated completed `infra_error` slot, keep `--no-resume` and the single trial ID. See [Trial outcomes and retries](../benchmarks/benchmark-configuration.md#trial-outcomes-and-retries).

#### Native trial scheduling

Heavy trials include Containerlab, topology size `l`, tasks with an explicit `iosxr` or `routeros` device profile, and environments registered as heavy (`k8s_lab`, `llmd_lab`, `iosxr_simple_bgp`). Within one benchmark run, heavy and light trials run at different times. With `--heavy-batch-size 1`, each heavy trial runs alone within its run. Independent benchmark runs and manually started sessions can still share the host. While a heavy trial waits, NIKA can start up to one batch of later light trials before draining the running light trials. While heavy trials run, other heavy trials can fill free slots. Parallel groups use spawned processes.

#### Failure handling and cleanup

On a trial timeout, NIKA sends SIGTERM to the worker and allows up to 60 seconds for sandbox, MCP gateway, and environment cleanup. It sends SIGKILL if the worker is still running. A timeout before readiness leaves the slot incomplete. For a timeout after readiness, see [Timeout outcome precedence](../development/benchmark-contracts.md#timeout-outcome-precedence) and [Trial `score_status`](../benchmarks/root-cause-evaluation.md#trial-score_status).

The `max_steps` budget applies separately to diagnosis and structured submission. See [Agent settings](configuration.md#agent-settings) for the agent's wall-clock budget, [MCP settings](configuration.md#mcp-settings) for client deadlines, and [Run commands on environment nodes](../agents/mcp-servers.md#run-commands-on-environment-nodes) for `exec_shell` and `device_read` timeouts.

| Trial failure | Stops batch under `--abort-on-error --retry-passes 0` |
| --- | --- |
| Counted `agent_failed` finalized normally by the worker (for example an agent exception or returning without a submission) | No |
| Parent watchdog `--case-timeout` kill, including one finalized as `agent_failed` | Yes |
| Setup, infrastructure, endpoint, or unexpected worker-crash error surfaced to the batch runner | Yes |

On abort in a parallel batch, NIKA signals the other workers, gives them the same cleanup window, and attempts to close sessions left under the run. A serial batch stops after the failed trial's own cleanup.

If cleanup warns that a session remains or that session listing failed, run `nika session ps`. Match the active session IDs to the warning or the trial `run.json` files under the aborted run's `--result_dir`. Confirm that each session belongs to the run before closing it with `nika session close --session_id <id>`.

### Generate and select candidate cases

- **`nika benchmark generate [--output DIR]`**: write the executable candidate pool (default `benchmark/working/pool`) and print how many candidate files and inject options it produced.
- **`nika benchmark generate --validated-only`**: keep IOS XR and RouterOS cases only for cells that `validate-profiles` recorded as validated.
- **`nika benchmark validate-profiles [--list] [--native-only] [--environment ENV] [--device-profile P] [--failure F] [--limit N] [--rerun]`**: run one case per (environment, device profile, failure) cell end to end and record the result in `benchmark/working/validation/device_profiles.yaml`. Heavy: cells run one at a time under `/tmp/nika-heavy-lab.lock`.
- **`nika benchmark select [--pool DIR] [--output PATH] [--seed N] [--skip-audit]`**: pick a compact case subset from the audited pool (default output `benchmark/working/cases.yaml`, seed `42`). `--skip-audit` bypasses the pool audit gate; avoid it for release candidates.

### Freeze a release

**`nika benchmark freeze --version VERSION --source DIRECTORY [--admission PATH]`** validates the [admission receipt](../benchmarks/benchmark-audit.md) and creates `benchmark/releases/VERSION/` with `RELEASE.yaml`, the validated splits (`dev.yaml` and `test.yaml`), and a copy of `admission.json`. It refuses to overwrite an existing destination.

The receipt defaults to `DIRECTORY/admission.json`. For a newly generated receipt, use a Git-ignored path such as `runtime/` or a path outside the repository and pass it with `--admission`. The clean-checkout check includes untracked files.

```shell
nika benchmark freeze --version 0.3.0 \
  --source benchmark/candidates/0.3.0 \
  --admission "${ADMISSION_RECEIPT:?set to the admission.json path produced by release admission}"
```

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

Benchmark exposes `-a`, `-p`, `-m`, `-n`, and `-e`. `-n` applies to every agent. `-e` (`--reasoning-effort`) overrides `agent.reasoning_effort` from `config/nika.yaml` and accepts the same values as `nika agent run -e`.

### Single-case mode

Use `--session-tag TAG` or `benchmark.session_tag` to label a generated session ID (`YYYYMMDD-HHMMSS-TAG-{hex}`). Batch runs derive session IDs from the trial ID and results directory.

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

- **`nika eval metrics [--session_id ID] [--result_dir PATH]`**: regrade closed sessions, overwrite `eval_metrics.json`, and update `score_status` in `run.json`. With `--result_dir` and no `--session_id`, the command regrades every closed session under that directory. Bulk regrading can change `no_submission` to `scored` for a timed-out trial with an unfinished schedule. To repair a release run, pass `--session_id` and check that the trial's schedule, if present, completed without error. See [Run offline eval](../benchmarks/root-cause-evaluation.md#run-offline-eval) for the full procedure.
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

The CSV includes closed sessions with `run.json`, `ground_truth.json`, and `eval_metrics.json` that match the selected filters. `llm_judge.json` is optional and merged when present.

### `nika eval summary` report output

After writing the CSV, the command prints headline scores, run health, a fault-vs-healthy split, per-dimension breakdowns, and the most frequent RCA confusions.

| Option | Meaning |
|--------|---------|
| `--report` / `--no-report` | Print the terminal report (default: on). `--no-report` restores CSV-only output for CI |
| `-g` / `--group-by` | Breakdown dimension, repeatable: `domain`, `env`, `problem`, `size` (default: all four) |
| `--metric` | Metric used to sort rows and draw bars: `rca_f1` (default), `localization_f1`, `detection_score` |
| `--top` | Max rows per breakdown table; `0` shows all (default: 15) |
| `--json` | Also write the report aggregates to this JSON path |

Use `--json PATH` for the exact report aggregates, including `n_trials_expected`. The CSV exports stored metric values and omits `score_status`. The report considers `success` and `agent_failed` outcomes and credits numeric scores only for `scored` trials. A filtered report uses the number of CSV rows as its denominator. A closed error or aborted attempt with the required artifacts can enter that denominator while contributing no score. A retryable failure that closes without `eval_metrics.json` is absent from the CSV and the filtered denominator. See [Aggregate (leaderboard and `nika eval summary`)](../benchmarks/root-cause-evaluation.md#aggregate-leaderboard-and-nika-eval-summary) for denominator rules, legacy records, and differences from leaderboard aggregation.

`nika benchmark run` prints the same report format for the eligible trials it finds in the results directory. On a release with optional vendor twins, a default run uses the mandatory trial count as the minimum denominator. Completed vendor twins already in the directory can contribute scores and increase the denominator if the total number of eligible records exceeds that minimum. A standalone, unfiltered `nika eval summary` uses the full split count from run metadata as its minimum, so the headline means can differ.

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
| `--name TEXT`, `--authors TEXT` | Instead of `--submission`: entry name and authors, from which `submit` generates the metadata and README |
| `--out DIR` | Scores package directory (default `{result_dir}/{YYYYMMDD}_{slug}/`); trajectories go to a sibling `{name}_trajectories/` |
| `--draft` | Open the GitHub PR as a draft |
| `--title TEXT` | GitHub PR title (default `Add submission <package>`) |
| `--body TEXT` | GitHub PR body (default: a short generated summary) |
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

- **`nika remote serve [--host 0.0.0.0] [-p 8700]`**: run the lab-host daemon. The current control plane has no shared-token option; protect it at the network boundary.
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
