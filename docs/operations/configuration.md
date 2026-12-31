# Run configuration reference

To check the settings for your next run, display the active configuration. NIKA validates the file and keeps credentials out of the output.

```shell
uv run nika config show
```

The [installer](installation.md) creates `config/nika.yaml` for run settings and `.env` for credentials. For a manual checkout, copy [`config/nika.example.yaml`](../../config/nika.example.yaml) and [`.env.example`](../../.env.example) to those paths if missing. See [Authentication](agent-sandbox.md#authentication) for provider keys and subscription login.

To save a change, use `nika config set` for scalar values. Edit lists and maps directly in YAML. For example, to run two light trials at a time, set `benchmark.batch_size` and review the result.

```shell
uv run nika config set benchmark.batch_size=2
uv run nika config show
```

## Compare agent profiles

Keep your [sandbox settings](agent-sandbox.md#choose-a-sandbox-runtime) by copying the active configuration. Each `--run-config` file stands alone. Use the [per-agent templates](../../config/) as a reference for the copy's `agent` settings. The following example requires [OpenAI access for Codex](agent-sandbox.md#authentication). Choose a model available to your account.

```shell
cp config/nika.yaml config/cli.codex.yaml
uv run nika config set --run-config config/cli.codex.yaml agent.type=cli.codex agent.provider=openai agent.model=gpt-5-mini
uv run nika agent run --run-config config/cli.codex.yaml --problem dc_clos_s_link_down
```

---

Use the tables below to check which setting controls a run and what happens when you omit it.

## Configuration precedence

Select the file with `--run-config PATH` or `NIKA_RUN_CONFIG`. The file must exist. By default NIKA reads `config/nika.yaml`, or the schema defaults if you have not created it. CLI flags take priority over the selected file, and missing keys use the [schema defaults](../../src/nika/run_config/schema.py) below. For example, the [installer template](../../config/nika.example.yaml) sets a provider and model, while the schema leaves `agent.model` unset. A run needs a model in YAML or via `-m/--model`.

Relative result paths resolve from the repository root. NIKA rejects unknown YAML keys and out-of-range values; for deprecated keys carried over from earlier checkouts, see the [migration guide](../compat/migration.md). `nika config set` validates changes before writing and preserves comments.

## `agent` settings

| Key | Schema default | Meaning and constraints |
| --- | --- | --- |
| `agent.type` | `byo.langgraph` | Agent registry name. Run `uv run nika agent list` for available names. |
| `agent.provider` | `openai` | Provider name. The selected agent must support it. |
| `agent.model` | `null` | Canonical model id for the active agent type. |
| `agent.base_url` | `null` | Required for `provider: custom`. Use the OpenAI-style API root, usually ending in `/v1` (for example `http://localhost:8000/v1`), not the bare host and port. Other providers ignore it; set `OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, or `DEEPSEEK_BASE_URL` in `.env` to route them through a gateway. Set via YAML, `nika config set agent.base_url=...`, or `--base-url` on `agent run` / `benchmark run`. |
| `agent.max_steps` | `20` | Host-enforced model request budget for each of diagnosis and structured submission, for every sandboxed agent, including sub-agent requests. Unstructured submission runs outside it. Must be at least `1`. See [Step limit](../agents/agent-reference.md#step-limit). |
| `agent.tool_call_limits` | `{}` | Set a separate cap on primitive MCP calls for `diagnosis` and `submission`. For example, `{diagnosis: 60}` leaves submission unlimited. A zero cap blocks all calls in that phase. On published 0.1.0 and 0.2.0 engines, all agents must leave `agent.tool_call_limits` empty because these engines reject per-phase tool-call limits. |
| `agent.fixed_model` | `false` | Require sandbox generation requests to name the selected model. The proxy also blocks other write operations except message token counting. |
| `agent.timeout_sec` | `1800` | Wall-clock budget in seconds for one agent run (diagnosis plus submission). Applies to every agent type. When it expires, NIKA stops the agent and cleans up its sandbox. In benchmark batch runs, the [counted agent failures](../../specs/benchmark-contracts.md#counted-agent-failures) rules decide the trial's outcome. Keep it below `benchmark.case_timeout_sec`. Set `0` to disable it. |
| `agent.enable_skills` | `true` | Load the shared skill library for Claude, Codex, OpenCode, and DeepSeek Harness agents. |
| `agent.submit_reject_limit` | `5` | Max consecutive `submit()` validation failures. After the last one, `submit()` refuses every later call for the session, including valid ones. Set `0` to disable the cap. |
| `agent.reasoning_effort` | `null` | Reasoning effort. When unset, built-in harnesses use `medium` and `community.sade` and added agents get none. Accepted levels depend on the agent; see [Reasoning effort](../agents/agent-reference.md#reasoning-effort). |
| `agent.max_tokens` | `8192` | Output-token cap per model response. BYO agents pass it to the model client; `cli.claude` and `sdk.claude_sdk` set `CLAUDE_CODE_MAX_OUTPUT_TOKENS`. `cli.codex`, `sdk.codex_sdk`, and `community.sade` do not apply it and record `null`. Benchmark runs record it in the run identity. Must be at least `1`. |
| `agent.temperature`, `agent.top_p`, `agent.seed` | `null` | Sampling parameters for `byo.langgraph` and `byo.mcp_agent`. Unset values are omitted from the request. `temperature` must be at least `0`, `top_p` in `(0, 1]`. Anthropic and DeepSeek clients ignore `seed`. Benchmark runs and `run.json` record the explicit values, or `"server default"`, as `sampling`. |
| `agent.llm.timeout_sec` | `480` | LLM request timeout used by the `byo.langgraph` model factory. Must be non-negative. With streaming it bounds the wait between chunks, not the whole response. |
| `agent.llm.max_retries` | `2` | LLM retries used by the `byo.langgraph` model factory. Must be non-negative. |
| `agent.llm.stream` | `true` | Stream LLM responses in the `byo.langgraph` model factory. Set `false` for OpenAI-compatible servers that do not support streaming or `stream_options`. |
| `agent.submission.mode` | `structured` | For sandboxed agents, `structured` uses the agent’s model to submit. With `unstructured`, the configured [mappers](../agents/agent-reference.md#shared-run-contract) interpret the frozen report. Oracle and mock always submit structured answers. Only structured runs qualify for the leaderboard. |
| `agent.submission.provider` | `null` | `unstructured` with one mapping model: required. Omit it when you set `mappers`. Provider of the mapping model; credentials come from `.env` as for `agent.provider`. |
| `agent.submission.model` | `null` | `unstructured` with one mapping model: required. Omit it when you set `mappers`. Mapping model id. Its output is capped by `agent.max_tokens`, also for agents that ignore that setting. |
| `agent.submission.base_url` | `null` | `unstructured` with one mapping model; omit it when you set `mappers`. Endpoint for `provider: custom`; defaults to `agent.base_url`. |
| `agent.submission.samples` | `1` | `unstructured` with one mapping model; omit it when you set `mappers`. Independent mappings of the report; NIKA submits the most frequent valid answer (ties go to the earliest). Each mapping gets one corrective retry when its answer is invalid. |
| `agent.submission.temperature` | `null` | `unstructured` with one mapping model; omit it when you set `mappers`. Sampling temperature of the mapping model; `null` sends no temperature, so the endpoint's default applies. Set it explicitly when you need a specific value, such as `0`. |
| `agent.submission.mappers` | `null` | `unstructured` only. A list of mapping models, used instead of `provider`, `model`, `base_url`, `samples`, and `temperature`; each entry takes those five fields plus `weight` (default `1`). Each model settles on its own most frequent valid answer, then casts one vote. The answer with the most votes wins; ties go to the answer whose supporter has the highest `weight`, then to the earlier entry. |
| `agent.submission.min_agreement` | `1` | `unstructured` only. Number of mapping models that must vote for the winning answer. When no answer reaches it, nothing is submitted and the trial is scored as having no submission. At most the number of `mappers`. |
| `agent.access.role` | `default` | Diagnosis access role for the run. `--role` on `agent run` / `benchmark run` overrides it. The role must exist in `agent.access.roles`. Benchmark runs record it in the run identity. |
| `agent.access.roles.<role>.tools` | `["*"]` | MCP tools the agent may call during diagnosis. `*` allows every tool. Submission always allows only `submit`. |
| `agent.access.roles.<role>.node_roles` | `["*"]` | Scenario node roles that node-targeted tools may address. `*` allows every role. |
| `agent.access.roles.<role>.node_ids` | `[]` | Extra node names allowed regardless of `node_roles`. |

Check [provider support by agent](../agents/agent-reference.md#providers) before switching models. Store [model and sandbox credentials](agent-sandbox.md#authentication) in `.env`. For trajectory uploads, see [leaderboard submission](../benchmarks/leaderboard-submission.md).

## `nika` settings

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `nika.result_dir` | `results` | Parent directory for session and benchmark artifacts. |
| `nika.execution.mode` | `native` | Run benchmark environments on the host. Select `firecracker` to [restore trials from microVM images](firecracker.md#when-to-use-it). |
| `nika.remote.enabled` | `false` | Route lab lifecycle calls to the remote control plane. |
| `nika.remote.url` | `null` | Remote control-plane base URL. Required when remote mode is enabled. |
| `nika.remote.artifact_root` | `null` | Reserved path carried in the remote client configuration. Current workflows do not consume it. |
| `nika.sandbox.backend` | `null` | With `null`, NIKA uses the E2B backend with the configured URL or the local AgentENV address. Set `sbx` for Docker Sandboxes or `e2b` to configure E2B explicitly. See [Choose a sandbox runtime](agent-sandbox.md#choose-a-sandbox-runtime). |
| `nika.sandbox.url` | `null` | Address of an E2B-compatible service that serves its API and sandboxes at one address. With both settings null, NIKA uses `http://127.0.0.1:8800`. With explicit `e2b` and a null URL, NIKA uses `E2B_DOMAIN` if set or E2B cloud. Docker Sandboxes ignores this setting. |
| `nika.sandbox.keep` | `false` | Keep the sandbox after the agent exits. An E2B sandbox stays until `nika session close` or the end of its lifetime. |
| `nika.sandbox.cpus` | `2` | vCPU count per sandbox. `null` lets sbx give each sandbox every host vCPU, or E2B use the service default. |
| `nika.sandbox.memory` | `4g` | Memory limit per sandbox. `null` lets sbx use half of host memory, or E2B use the service default. |
| `nika.sandbox.offline_sdk_wheels` | `true` | `sbx` only: stage cached SDK wheels for SDK and SADE sandboxes. Set `false` to install packages from PyPI inside the sandbox. |
| `nika.sandbox.upstream_proxy` | `null` | `sbx` only: proxy used by the shared `sandboxd` process and host `sbx` commands. |
| `nika.judge.provider` | `openai` | Provider used by `nika eval judge` when the CLI does not override it. |
| `nika.judge.model` | `gpt-5-mini` | Judge model used when the CLI does not override it. |
| `nika.k8s.access` | `auto` | `auto` and `mcp` register the Kubernetes MCP server. `kubectl_only` skips it. |
| `nika.k8s.apiserver` | `null` | Optional Kubernetes API server override for the host-side client. |

### State directory

By default, NIKA stores `runtime/` and `.nika_cache/` at the root of the main Git checkout (the parent of `git rev-parse --git-common-dir`), so every worktree of the same repository shares sessions and caches. When the source tree is not a Git checkout, they live at the repository root. To keep them elsewhere, set `NIKA_STATE_DIR` to an absolute path before NIKA starts; NIKA does not see sessions recorded under the previous state directory.

NIKA writes persistent state, caches and logs to the state directory and results to the results directory. Containerlab uses a separate temporary directory for running labs. Session state, logs, locks, the [resource monitoring](resource-monitoring.md) configuration, the `nika tui` history, and the [Codex subscription login](agent-sandbox.md#subscriptions) are created under `runtime/`. The monitoring and sandbox guides say how files made by earlier versions are handled; `nika tui` starts a new history.

### Firecracker settings

These keys under `nika.execution.firecracker` apply when `nika.execution.mode` is `firecracker`. Check the [host requirements](firecracker.md#set-up-the-host-once) before enabling it.

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `root` | `runtime/firecracker` | Directory for the base image, saved environments and trial copies. Relative paths start at the checkout. |
| `vm_cpus` | `4` | Base vCPU count. Must be at least one. |
| `vm_memory` | `4GiB` | Base VM memory. Some environments need [larger VMs](firecracker.md#vm-size). |
| `vm_cpus_overrides`, `vm_memory_overrides` | `{}` | Override the calculated size by environment ID or `<scenario>@<device_profile>`. |
| `huge_pages` | `true` | Use [2 MiB huge pages](firecracker.md#huge-pages) reserved on the host. |
| `verify_after_restore` | `true` | Verify restored environments before injecting the failure. |
| `case_images` | `false` | Save a [snapshot after injection](firecracker.md#case-images-optional) so repeated trials start with the same fault. |
| `clean_after_run` | `false` | Delete the [images used by a run](firecracker.md#manage-lab-images) when it ends. |

### Lab lifecycle settings

| Key | Default | Meaning and constraints |
| --- | ---: | --- |
| `nika.lab.deploy_attempts` | `3` | Kathara deployment attempts. Must be at least `1`. |
| `nika.lab.deploy_ready_timeout_sec` | `90` | Time allowed for all Kathara machines to enter the running state. Must be non-negative. |
| `nika.lab.deploy_settle_sec` | `5` | Delay after deploy on Kathara and Containerlab. NIKA skips it when the environment defines `startup_verify_lab()` or overrides `verify_lab()`. Must be non-negative. |
| `nika.lab.undeploy_verify_timeout_sec` | `60` | Time allowed for Kathara containers to disappear after undeploy. Must be non-negative. |
| `nika.lab.ready_max_wait_sec` | `180` | Default startup-verification polling window for scenarios that implement `verify_lab()`. A scenario-level `VERIFY_MAX_WAIT_SEC` overrides it. Must be non-negative. |
| `nika.lab.ready_retry_delay_sec` | `5` | Default delay between startup-verification attempts. A scenario-level `VERIFY_RETRY_DELAY_SEC` overrides it. Must be non-negative. |
| `nika.lab.failure_verify_max_attempts` | `3` | Calls to `verify_fault()` before injection fails. Must be at least `1`. |
| `nika.lab.failure_verify_retry_delay_sec` | `5` | Delay between fault-verification attempts. Must be non-negative. |
| `nika.lab.containerlab_max_workers` | `2` | Passed to `clab deploy --max-workers`. Limits concurrent node create and virtual-wire workers. Must be at least `1`. Lower this on memory-tight hosts when Containerlab labs OOM during deploy. |

### MCP settings

| Key | Default | Meaning and constraints |
| --- | ---: | --- |
| `nika.mcp.read_timeout_sec` | `120` | MCP request timeout for the shared LangGraph, AutoGen, and mcp-agent clients, and the per-call `tool_timeout_sec` for the Codex agents (`cli.codex`, `sdk.codex_sdk`). Non-positive values disable the shared clients' timeout and leave `tool_timeout_sec` unset, so Codex uses its own default. |
| `nika.mcp.gateway_host` | `127.0.0.1` | Host address for the session MCP gateway. |
| `nika.mcp.gateway_port` | `0` | Gateway port. `0` selects a free port; negative values are invalid. |

### Static validation

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `nika.static_validation.enabled` | `false` | Run the optional Batfish verifier before deployment for supported ISP Kathara FRR scenarios and Containerlab SONiC scenarios (`isp_<topology>` and `min3clos`). |
| `nika.static_validation.batfish_heap` | `8g` | Java heap (`<n>m` or `<n>g`) for the Batfish container NIKA creates. Remove the existing container to apply a new value. |

The CLI flag `--static-validation` overrides this setting for one run. Use `--no-static-validation` to force the runtime-only path.

### Runtime validation

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `nika.runtime_validation.depth` | `light` | `light` polls `startup_verify_lab` when present (bounded readiness). `full` always polls `verify_lab` (deep connectivity and contract intents where implemented). |
| `nika.runtime_validation.failure_effect` | `false` | After failure inject, compare healthy vs faulty contract evidence (deep runtime ± Batfish when artifacts exist). Off by default; does not affect `verify_fault`. |

Default production and benchmark paths use light runtime checks without Batfish or failure-effect validation. For the deep maintainer path, set `depth: full`, `failure_effect: true`, and optionally `static_validation.enabled: true`.

### Monitoring

`nika observability on` applies the sampling and remote-write settings to the monitoring stack; run it again after changing them. The `share` settings apply to each new run link: changing them, or running `on` again, leaves links that are already open as they are. See [monitor benchmarks and lab resources](resource-monitoring.md) and, for revoking open links, [share a run's dashboard](resource-monitoring.md#share-a-runs-dashboard).

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `nika.metrics.scrape_interval` | `15s` | How often Prometheus scrapes and cAdvisor samples. Accepts whole seconds from `5s` to `60s` or `1m`. |
| `nika.metrics.remote_write.enabled` | `false` | Also push NIKA's series to `nika.metrics.remote_write.url`. Requires the URL and the token. |
| `nika.metrics.remote_write.url` | `null` | Remote-write endpoint that also receives NIKA's series, such as Grafana Cloud's Prometheus. The token is `NIKA_METRICS_REMOTE_WRITE_TOKEN` in `.env`. |
| `nika.metrics.remote_write.username` | `null` | Basic-auth username, such as the Grafana Cloud instance ID. Null sends the token as a bearer token. |
| `nika.metrics.share.enabled` | `false` | Give each benchmark run a public dashboard link through a Cloudflare Quick Tunnel. |
| `nika.metrics.share.ttl_days` | `7` | Days until a run's link stops working, from 1 to 30. |
| `nika.metrics.share.allowed_emails` | `[]` | Addresses (or patterns such as `*@example.com`) allowed to view a link after an emailed one-time code. Empty: anyone with the link. |

## `benchmark` settings

| Key | Default | Meaning and constraints |
| --- | --- | --- |
| `benchmark.release` | `null` | Benchmark release selected when `--release` is absent. |
| `benchmark.split` | `null` | Release split selected when `--split` is absent. |
| `benchmark.batch_size` | `1` | Max concurrent light trials (sliding window). Must be at least `1`. |
| `benchmark.heavy_batch_size` | `1` | Maximum number of concurrent heavy trials. Must be at least `1`. Heavy trials run separately from light trials. See [batch scheduling](cli-reference.md#batch-run-options) for the order. |
| `benchmark.case_timeout_sec` | `2400` | Hard wall-clock limit per trial. Set `0` to disable it. |
| `benchmark.continue_on_error` | `false` | Continue the batch after a failed trial. |
| `benchmark.endpoint_failure_threshold` | `3` | Pause new trials after this many `endpoint_failed` outcomes. A `success` or `agent_failed` outcome resets the count. Must be at least one. |
| `benchmark.endpoint_backoff_initial_sec` | `5` | Seconds before the first model endpoint probe, capped by `endpoint_backoff_max_sec`. Must be positive. |
| `benchmark.endpoint_backoff_max_sec` | `60` | Maximum delay in seconds between probes. The delay doubles after a failed probe. Must be positive. |
| `benchmark.endpoint_wait_timeout_sec` | `900` | Maximum seconds to wait for recovery before stopping the run. Must be positive. Resume after the endpoint recovers. |
| `benchmark.retry_passes` | `0` | Additional passes over failed or incomplete trials. Must be non-negative. |
| `benchmark.resume` | `true` | Reuse completed trial slots in the result directory. |
| `benchmark.session_tag` | `null` | Optional tag added to benchmark session identifiers. |

Choose the tasks and injection parameters with `--release` or a `--config` matrix. See [benchmark configuration](../benchmarks/benchmark-configuration.md).
