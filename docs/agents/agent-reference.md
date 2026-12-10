# Agent configuration and telemetry reference

Use [Choose and run an agent](agent-implementations.md) for setup walkthroughs and [Custom agent integration](custom-agents.md) to implement an agent. This reference records provider support, limits, telemetry semantics, and implementation details.

[`protocols.py`](../../src/agent/protocols.py) defines the shared contract. [`registry.py`](../../src/nika/agents/registry.py) maps the CLI names below to their implementations. Confirm the installed checkout with `uv run nika agent list`.

## Agent catalog

| CLI name | Orchestration | Execution | Skill support |
| --- | --- | --- | --- |
| `byo.langgraph` | LangGraph ReAct workers | Sandbox, `shell` template | No |
| `byo.mcp_agent` | mcp-agent `Agent` workers | Sandbox, `shell` template | No |
| `byo.autogen` | AutoGen `AssistantAgent` workers | Sandbox, `shell` template | No |
| `cli.codex` | Codex CLI, two phases | Sandbox, `codex` template | Shared Codex skills |
| `cli.claude` | Claude Code CLI, two phases | Sandbox, `claude` template | Shared Claude skills |
| `cli.opencode` | OpenCode CLI, two phases | Sandbox, `shell` template | Shared skills under `.opencode/skills/` |
| `cli.dsh` | DeepSeek Harness `dsh --profile headless`, two phases | Sandbox, `shell` template | Shared skills under `.agents/skills/` + `AGENTS.md` |
| `sdk.codex_sdk` | `openai-codex`, two threads | Sandbox, `shell` template | Shared Codex skills |
| `sdk.claude_sdk` | `claude-agent-sdk`, two sessions | Sandbox, `shell` template | Shared Claude skills |
| `community.sade` | Claude Agent SDK with a 15-skill library | Sandbox, `shell` template | SADE library |

Two deterministic agents read the ground truth, so they run in the NIKA process and are not for benchmark comparisons. The `mock` agent supports tests and pipeline checks. The `oracle` agent runs each task's reference diagnosis and checks that the task can be solved with the agent tools; see [Oracle solver](../benchmarks/oracle-solver.md).

## Shared run contract

Every agent runs the same pipeline:

1. **Diagnosis.** The agent inspects the live lab through the diagnosis MCP servers and writes a free-text report.
2. **Freeze and advance.** The host records the report as `diagnosis_frozen` in `messages.jsonl` and moves the MCP gateway to the submission phase. The gateway then returns the fault ontology and the resource catalog.
3. **Submission.** The frozen report and that context become the answer recorded by the task MCP `submit` tool. Submission has no diagnosis tools, so it cannot investigate again. `agent.submission.mode` selects who answers:

| Mode | Who answers | Use it for |
| --- | --- | --- |
| `structured` (default) | The agent's own model, with only the `submit` tool. Built-in harnesses use their own submission worker; other agents get NIKA's default, the `byo.langgraph` submission agent. | Leaderboard and comparable runs: the score includes how well the agent's model fills the answer. |
| `unstructured` | One or more separate models set in `agent.submission`, the same for every agent type. Each model returns a JSON answer for each of its `samples` calls and keeps its most frequent one; with several models, the models then vote. NIKA submits the chosen answer once. | Comparing diagnosis reports when agents use different models or none, independent of each model's tool calling. |

Unstructured runs record the submission model in the run identity and cannot be packed for the leaderboard.

A completed run writes `messages.jsonl` under the session result directory, and `submission.json` when a submission is accepted. The [root-cause scoring reference](../benchmarks/root-cause-evaluation.md) defines the submission schema.

> **Failed diagnosis.** Return a nonblank report, and start it with `ERROR:` only when the diagnosis failed. The default `DiagnosisAgent.run_diagnosis` fails the run before submission for a blank or `ERROR:` report. For proxy budget stops, see [Step limit](#step-limit).

## Run settings

Configure shared values in `config/nika.yaml` or override them on `nika agent run`:

| CLI flag | Configuration key | Schema default |
| --- | --- | --- |
| `-a`, `--agent` | `agent.type` | `byo.langgraph` |
| `-p`, `--provider` | `agent.provider` | `openai` |
| `-m`, `--model` | `agent.model` | None |
| `-n`, `--max-steps` | `agent.max_steps` | `20`. See [Step limit](#step-limit). |
| (run config only) | `agent.timeout_sec` | `1800`; wall-clock budget for the whole agent run, for every agent |
| (run config only) | `agent.max_tokens` | `8192`; output-token cap per model response, for every LLM agent except `cli.codex`, `sdk.codex_sdk`, and `community.sade` |
| `-e`, `--reasoning-effort` | `agent.reasoning_effort` | `medium` for built-in harnesses; see [Reasoning effort](#reasoning-effort) |
| `--base-url` | `agent.base_url` | None |

See [Run configuration](../operations/configuration.md) for precedence, defaults, and validation rules.

### Step limit

A [step](../../GLOSSARY.md#step) is one completed model generation request sent through the sandbox model proxy. For sandboxed agents, diagnosis and structured submission each get a budget of `max_steps`. In a scheduled sandbox run, all diagnosis attempts share one budget until submission begins. Unstructured submission uses the models configured in `agent.submission` on the host, outside this budget. The budget and the recorded steps can differ: some failed requests, such as provider client errors and redirects, use budget without adding a step, so the proxy can stop a phase that shows fewer than `max_steps` steps.

The phase can finish normally after the last allowed response. When the proxy refuses another generation request because the budget is spent, NIKA stops the phase.

- **Diagnosis.** After a budget stop, submission proceeds only if the proxy recorded nonblank assistant text from a completed reply. For a scheduled run, the diagnosis attempt must also have started after the last scheduled operation finished. Otherwise, the run fails before submission. See [Agent completion and scoring](../benchmarks/scheduling.md#agent-completion-and-scoring).
- **Structured submission.** NIKA preserves any answer already recorded through `submit`. If no answer was accepted, the run has no submission.

**Diagnosis report recovery.** NIKA prefers the latest nonblank assistant text from a completed reply to a request that offered tools and falls back to the latest nonblank text from any completed diagnosis reply. In a scheduled run, the final attempt can hit the limit before producing a reply and still use text from an earlier attempt. When submission proceeds, NIKA forwards the recovered text even if it starts with `ERROR:`.

See [Troubleshooting proxy step-limit responses](#troubleshooting-proxy-step-limit-responses) for which responses use the budget and how to fix each HTTP error.

The sandboxed harnesses listed below use `max_steps` to set their own turn limits. Differences in turn counting, sub-agent requests, and context compaction can exhaust the proxy budget before the harness reaches its limit. The proxy charges only OpenAI- and Anthropic-style generation requests (`/chat/completions`, `/completions`, `/responses`, `/responses/compact`, and `/messages`). Because rate limits and server errors do not use the budget, a harness needs its own retry limit.

| Agent | Harness limit |
| --- | --- |
| `byo.langgraph` | `ModelCallLimitMiddleware(run_limit=max_steps)` |
| `byo.mcp_agent` | mcp-agent `max_iterations` |
| `byo.autogen` | `max_tool_iterations = max_steps - 1`, plus one reflection turn that writes the report |
| `cli.claude` | `claude --max-turns` |
| `cli.opencode` | NIKA counts model responses in the `opencode run --format json` stream and stops OpenCode when a response past the limit starts |
| `cli.dsh` | NIKA counts model responses in the `dsh --profile headless --json` stream and stops the harness when a response past the limit starts |
| `cli.codex` | NIKA counts model responses in the `codex exec --json` stream and stops Codex when a response past the limit starts |
| `sdk.claude_sdk`, `community.sade` | Claude Agent SDK `max_turns` |
| `sdk.codex_sdk` | NIKA counts `thread/tokenUsage/updated` notifications, one per model response, and interrupts the turn past the limit |
| `mock`, `oracle` | Not applicable (no LLM; runs in the NIKA process) |

#### Troubleshooting proxy step-limit responses

After a budget stop, find the budget refusal in `model_calls.jsonl` and inspect the earlier generation requests of the same agent run and `phase`; diagnosis and structured submission have separate budgets, and a session that ran the agent more than once has rows from each run. To isolate one run, keep the rows whose timestamps fall between its `agent_start` and its `agent_end` or `agent_error` event in `nika.jsonl`. The Raw tab in [Inspect](../operations/session-inspect.md) previews the file; if the preview is truncated, open the full file in the session result directory. Rate-limited (429) and server-failed (5xx) requests did not spend budget. If earlier generation requests got a redirect or another client error from the provider, those spent budget; fix their cause.

If completed replies spent the budget, run the task again with a larger `max_steps`. The rerun is a separate debugging result: it writes separate results, leaves the original results unchanged, and does not replace the original trial's recorded outcome in the original benchmark run. Check that outcome first: a completed trial classified as `no_submission` contributes zero to the original benchmark mean, while a pending trial (for example `endpoint_failed` or `infra_failed`) can be recovered in the original run (see [When a trial counts](../benchmarks/evaluation-pipeline.md#when-a-trial-counts)). This recovery is separate from the debugging rerun below and works only in batch mode, meaning any `nika benchmark run` without a `SCENARIO` argument (see [Batch run options](../operations/cli-reference.md#batch-run-options)); a single-case `nika benchmark run SCENARIO` does not resume. Resume writes into the original result directory. It repairs a recoverable trial, such as one missing `eval_metrics.json` that has a valid submission, and keeps the original attempt; it reruns a trial it cannot repair and replaces that trial's artifacts. Resuming the whole selection can also clear and rerun other selected trials marked `infra_error` (see [Rerun trials with `infra_error`](../operations/cli-reference.md#rerun-infra-error-trials)). Both rebuilding missing metrics and scoring a replacement use the pinned benchmark engine when the release has one, and the installed NIKA scorer otherwise. To recover only that trial, repeat the original batch command with its original settings, including its `--max-steps` and `--result_dir`, and add `--resume` and `--task-id <task_id>__tNN` in place of other selectors. A one-trial rerun is not a full split for a leaderboard submission. Whether it gets a score depends on its outcome, as for any run; a rerun can still end without an accepted submission or with an unscored failure. Rerun it the same way you started it, with the same environment, failure, traffic, and telemetry options:

- **Benchmark trial.** A release that pins a benchmark engine is scored by that engine; other runs use the installed NIKA's scorer. For a release or ad hoc batch, repeat the original `nika benchmark run` command, keeping the original release and split for a release run or the original configuration for an ad hoc run, select the one trial with `--task-id` set to its trial directory name (`<task_id>__tNN`, see [Task ids](../operations/cli-reference.md#task-ids)) in place of any other selection, and pass a larger `--max-steps` and a new, unused `--result_dir`. The run's printed aggregate can cover the whole configured trial grid, so read the selected trial's score in `<result_dir>/trials/<task_id>__tNN/eval_metrics.json`. For a single-task `nika benchmark run`, which does not accept `--task-id`, repeat the original command and change only `--max-steps` and `--result_dir`.
- **Single task.** Repeat the original `nika agent run --problem` command with a larger `--max-steps` and a separate `--result_dir`.
- **Session staged by hand.** This path is scored by the installed NIKA's scorer, which writes `eval_metrics.json` and updates `run.json` in the new session's results directory only:
  1. Deploy a fresh session with your original `nika env run` options and keep the session ID it prints.
  2. If the original session had an injected failure, run the original `nika failure inject` command with `--session_id <new_id>`. If you started traffic with `nika traffic run`, repeat that command at the same point in the sequence with its traffic-pattern options, `--session_id <new_id>`, and no `--lab` override.
  3. Repeat the original `nika agent run` command with its configuration and overrides, with `--session_id` set to `<new_id>` and a larger `--max-steps` value, adding either flag if the original command lacked it.
  4. Close the session with `nika session close --session_id <new_id>`.
  5. Run `nika eval metrics --session_id <new_id>`, adding `--result_dir` if the session's results are outside the default results directory.

| Response | Cause | Action |
| --- | --- | --- |
| HTTP 400 `The LLM request budget (max_steps) of this phase is used up.` | The phase has no budget left. | Check the earlier responses as described above. |
| HTTP 429 `Model requests are still in flight. Retry this request.` | Requests still running hold the remaining budget. | The harness should back off and retry within its own retry limit or deadline. A running request that releases its reservation can let a retry through. Stop retrying at once on the budget error above. This response does not stop the phase. |
| HTTP 400 `The model proxy supports synchronous generation only.` | The proxy refuses batch generation and background Responses requests. | Use synchronous generation, with streaming if needed. |
| HTTP 4xx (other than 429) from the provider, on a generation request | The provider rejected the request. | Read the provider's error in the response body and fix its cause, such as the request or the credential (see [Authentication](../operations/agent-sandbox.md#authentication)). Each such response uses budget without counting as a step. |
| HTTP 3xx from the provider, on a generation request | The configured endpoint redirects. | Set the provider's API root that serves generation directly, without the generation route (see [Run configuration](../operations/configuration.md)), then start a new agent run. Each redirect uses budget without counting as a step. |
| HTTP 502 from the proxy | The proxy could not reach the provider or refresh the subscription login. | Restore network access or renew the login, then retry; to change the provider URL or credential, start a new agent run. |

A successful-status reply that the proxy detects as failed or broken off mid-stream uses no budget. The [proxy budget](../../src/nika/agents/sandbox/model_calls.py) holds the exact charging rules.

#### Evaluator metrics and older runs

Three views report `steps`, and their counts can differ:

- **Inspect** reads `model_calls.jsonl`, and estimates from the transcript only when that log is absent.
- **`eval_metrics.json`** is written when the session is evaluated, from the proxy log or, without it, from the transcript.
- **The `nika eval summary` CSV** prefers a readable proxy log and otherwise uses the stored value from `eval_metrics.json`. If that file stores no trace metric and the transcript or proxy log exists, the summary reparses the transcript and host logs, so it can show a count where `eval_metrics.json` has none, or fail on a malformed host log.

 When they disagree or `steps` is empty, check these causes:

- **No proxy log.** Runs from before the model proxy have no `model_calls.jsonl`. For Claude Code, the evaluator then counts distinct main-agent replies and leaves `steps` unavailable for a phase that has Claude assistant or result records but no main-agent reply ID, because Claude Code's `num_turns` also counts tool results. Inspect's estimate uses its own rules, and an earlier NIKA version may have stored a different count.
- **Older proxy log.** Entries written before the proxy recorded completion status count every HTTP 2xx generation request, so a failed or interrupted reply can count as a step.
- **Unreadable log.** If `model_calls.jsonl` or `tool_calls.jsonl` cannot be parsed, the evaluator records no step, token, or tool-call metrics, Inspect shows `—` when the proxy log is the unreadable one, and `nika eval summary` can stop with an error. To export the other sessions, select them with repeated `--session_id` options, copying each session ID from Inspect or the session's `run.json` rather than from a trial directory name, pass `--result_dir` when the run is outside the default results directory, and pass `--output` with a new CSV path, so the default summary file is not overwritten. This export uses the stored scores and leaves `eval_metrics.json` and the unreadable log unchanged.
- **Unreadable ground truth.** The evaluator records `steps` as `null`, while Inspect and the summary CSV can still show a count.

The [evaluator's trace parser](../../src/nika/evaluator/trace_parser.py), [summary export](../../src/nika/evaluator/result_log.py), and [Inspect's transcript estimate](../../src/nika/inspect/adapters.py) hold the exact rules.

## Providers

Store provider keys in `.env`. Set custom endpoint URLs with `--base-url`, `nika config set agent.base_url=...`, or YAML.

| Agent family | Providers |
| --- | --- |
| `byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.opencode` | `openai`, `anthropic`, `deepseek`, `custom` |
| `cli.codex`, `sdk.codex_sdk`, `cli.dsh` | `openai`, `deepseek`, `custom` |
| `cli.claude`, `sdk.claude_sdk`, `community.sade` | `anthropic`, `deepseek`, `custom` |

### Custom endpoint compatibility

Only `provider: custom` reads `agent.base_url`. Set it to the OpenAI-style API root, usually ending in `/v1`. OpenAI-family agents use chat completions; Claude-family agents require the Anthropic `/v1/messages` route. NIKA probes that route with an empty POST before creating a Claude-family sandbox; HTTP 404 fails the run with an endpoint error. The provider adapter strips the trailing `/v1` when configuring an Anthropic client, which appends `/v1/messages` itself.

Every agent runs in a sandbox, on Docker Sandboxes or E2B. The lab and MCP gateway remain on the host. See [Run agents in sandboxes](../operations/agent-sandbox.md) for setup, credentials, isolation, proxy settings, and troubleshooting.

## Reasoning effort

`byo.langgraph`, `byo.autogen`, `cli.codex`, and `sdk.codex_sdk` accept `none`, `minimal`, `low`, `medium`, `high`, or `xhigh`. `byo.mcp_agent` accepts `none`, `low`, `medium`, or `high`. `cli.claude` and `sdk.claude_sdk` pass it to Claude Code's `--effort` (`minimal` becomes `low`; `none` omits it). `cli.opencode` maps it to OpenCode's `--variant` (`xhigh` becomes `max`; `none` omits it). `cli.dsh` maps it to DeepSeek Harness thinking (`low`/`high`/`max`; NIKA `medium` maps to `high`; `none` omits it).

When neither `-e` nor `agent.reasoning_effort` sets a value, these built-in harnesses use `medium`. `community.sade` and added agents get no default: their authors configure reasoning themselves, and the agent receives `agent.reasoning_effort` as set. The effective value is recorded in the session, in the benchmark `run.json`, and in the leaderboard package identity.

On the `custom` provider, `byo.langgraph` enables thinking and sends `reasoning_effort` only for `low`, `medium`, and `high`, the levels OpenAI-compatible servers such as vLLM accept. On `deepseek`, `byo.langgraph` and `byo.mcp_agent` do not send it.

## Sandbox credentials and dependencies

Codex agents accept an OpenAI API key or a ChatGPT login; Claude agents accept an Anthropic API key or a Claude login. Complete the [subscription login](../operations/agent-sandbox.md#subscriptions) on the NIKA host before evaluating with a subscription; NIKA's model proxy adds it to the agent's requests on every runtime. Both families also support DeepSeek and compatible custom endpoints. Claude runs with `--bare` on API keys; with a subscription it skips `--bare` and reads `CLAUDE_CODE_OAUTH_TOKEN`, whose value is only a placeholder that the proxy replaces.

Each agent's Python packages are pinned per agent and installed in its sandbox, not in NIKA's environment. On sbx, sandboxes install host-cached wheels by default; set `nika.sandbox.offline_sdk_wheels: false` to use PyPI. See [Agent packages](../operations/agent-sandbox.md#agent-packages-optional-offline-wheels). On E2B, the [template](../operations/agent-sandbox.md#e2b-templates) already contains them.

## Community agents

Community implementations live under `src/agent/community/<name>/` and implement the shared agent contract. NIKA registers `community.sade`; its [reference](community/sade.md) covers dependencies, models, credentials, and skills.

## Inspect the active interface

```shell
uv run nika agent list
uv run nika agent run --help
```

Use [Run configuration](../operations/configuration.md) for every setting, [CLI](../operations/cli-reference.md#nika-agent) for command behavior, and [Testing](../development/testing.md#agent-tests-testsagent) for the agent test matrix.

## Trace event contract

`DiagnosisAgent` writes each phase's lifecycle events; in `unstructured` mode, NIKA writes the submission phase's events itself. The submission `agent_start` event records `submission_mode`, plus the mapping `provider`, `model`, `samples`, and `temperature` in `unstructured` mode, or `mappers` and `min_agreement` with several models. Unstructured runs also record each mapping attempt as `submission_sample` (`sample`, `attempt`, raw `text`, parsed `answer` or `error`) and each model's outcome as `submission_vote` (per-sample `answers`, `votes` with counts, and the `chosen` answer). With several models, `submission_sample` and `submission_vote` also carry the `mapper` index, `provider`, and `model`, and `submission_agreement` records the vote across models (each model's answer, `votes` with counts and model indices, `min_agreement`, and the `chosen` answer). Workers can record model and tool events using `MessageLogger` (or `AgentCallbackLogger` for LangChain) to display the investigation transcript. For evaluation, NIKA uses diagnosis-phase host records when available; trace-based counts are the fallback when the corresponding host record is absent. See [Step limit](#step-limit) for model-request accounting.

| Event | Worker payload | Meaning |
| --- | --- | --- |
| `llm_start` | `messages` | Model request begins. |
| `llm_end` | `text`, `model`, `usage_metadata` when available | Model response for the transcript. Usage supports `input_tokens`, `output_tokens`, and `reasoning_tokens` through the shared normalizer. |
| `tool_start` | `tool: {name}`, `input`, `tool_call_id` when available | Tool invocation for the transcript. |
| `tool_end` | Matching tool name/call ID, `output` | Tool result. |
| `tool_error` | Matching tool name/call ID, error details | Failed tool invocation for the transcript. |

The logger supplies timestamp and phase. Preserve real usage and errors; do not emit synthetic model events for deterministic code. See [`loggers.py`](../../src/agent/utils/loggers.py), [`usage.py`](../../src/agent/utils/usage.py), and [`trace_parser.py`](../../src/nika/evaluator/trace_parser.py) for supported payload normalization and native CLI/SDK transcript handling.

## Custom agent integration

Subclass [`DiagnosisAgent`](../../src/agent/base.py) and implement `diagnose(task_description) -> str`. The shortest path is one file, `src/agent/custom/<name>.py`, which runs as agent type `custom.<name>`; [Integrate a custom agent](custom-agents.md) describes it and its class attributes. The agent runs in its sandbox, one phase per process. The constructor reads the task from the sandbox workspace and keeps the run settings: `self.model`, `self.llm_provider`, `self.max_steps`, `self.max_tokens`, `self.reasoning_effort`, `self.session_id`, `self.scenario_name`, and `self.trace_dir` (where `messages.jsonl` lives). `self.diagnosis_mcp_config()` returns the diagnosis MCP servers. Model clients read the standard variables `OPENAI_BASE_URL`/`OPENAI_API_KEY` (or `ANTHROPIC_*`), which NIKA points at its host model proxy. A subclass that needs its own constructor calls `super().__init__(session_id, ...)` first.

Submission needs no code: NIKA answers from the frozen report as described in [the shared run contract](#shared-run-contract). The default `submit(diagnosis_report, context)` uses the agent's `model` and `llm_provider`, so an agent without a provider must override `submit` or run in `unstructured` mode. Override `submit` only to keep a framework's own submission worker; it must answer from the report and context alone, through the task MCP `submit` tool ([Python MCP client](#python-mcp-client)).

The host enforces the [step limit](#step-limit) and records model and MCP calls for evaluation. Workers can add transcript detail using the [trace event contract](#trace-event-contract). Lifecycle events, report freezing, and submission mode belong to the base class and host.

## Custom agent registration

NIKA describes every agent with one [`AgentSpec`](../../src/nika/agents/registry.py): the class to import, accepted providers, credential routing, and sandbox wiring. Provider validation, credential mapping, model defaults, and `nika agent list` all read the spec, so an agent never needs edits elsewhere in NIKA.

NIKA resolves `-a <name>` in this order:

1. Built-in harnesses in `BUILTIN_AGENTS`.
2. `custom.<name>`: the one-file agent `src/agent/custom/<name>.py`. NIKA builds its spec from the class attributes `dependencies`, `requires_python`, and `providers`, read from the source without importing it ([Integrate a custom agent](custom-agents.md#1-write-your-agent)).
3. Agents registered with `nika agent add <project>` and recorded in `config/agents.yaml`.
4. A `module.path:ClassName` import path, with default settings. NIKA finds the module on its own `sys.path`, for example through `PYTHONPATH`.

The rest of this section covers agents kept in their own project (3 and 4).

For an added agent, NIKA copies the project directory, or its `src/` directory, into the sandbox and puts it on `PYTHONPATH`; the project is never imported or installed in NIKA's environment.

The class receives the keyword arguments it declares among `session_id`, `model`, `llm_provider`, `max_steps`, `reasoning_effort`, `max_tokens`, and `stream_output`. Settings it does not declare are not passed.

### Manifest fields

`nika agent add` reads `nika-agent.yaml` from the project directory:

| Field | Default | Meaning |
| --- | --- | --- |
| `id` | required | Name for `-a`. Lowercase letters, digits, `.`, `_`, `-`; must not match a built-in harness. |
| `class` | required | `module.path:ClassName` of the harness. |
| `providers` | all | Providers accepted by CLI and YAML validation. |
| `credential_family` | `openai` | Client family that receives `deepseek` and `custom` credentials (`OPENAI_*` or `ANTHROPIC_*`). |
| `supports_max_tokens` | `true` | Whether `agent.max_tokens` applies and is recorded for the run. |
| `default_model` | none | Model used when neither `-m` nor `agent.model` sets one. |
| `sandbox` | none | Sandbox definition, described below. |

`nika agent add` fails if the module of `class` does not define it.

### Sandbox definition

An added agent runs in a sandbox like the built-in ones. NIKA keeps the network policy, credentials, and phase boundary; the agent can state its template, what to install, and which extra hosts it must reach while the sandbox is prepared:

```yaml
sandbox:
  base: shell                      # shell (default), claude, or codex
  install: ["nooa[mcp]==0.0.10"]   # default: [project].dependencies
  egress: [download.pytorch.org]   # reachable during setup only
```

The sandbox installs NIKA's pinned `langgraph` package set first, then `install` from PyPI. When `[project].requires-python` excludes the sandbox's Python, both go into an environment with a matching interpreter, as for [custom agents](custom-agents.md). Pin versions in `install` or in `pyproject.toml` so runs stay reproducible. On Docker Sandboxes, `egress` hosts are reachable only while NIKA installs those packages. After setup, the sandbox reaches the session MCP gateway and the host model proxy; model requests use `agent.provider`. E2B installs packages into the template, so `egress` is unused. See [network egress](../operations/agent-sandbox.md#how-sandboxes-stay-isolated). Files named `nika-agent.yaml` stay on the host.

## Python MCP client

If your framework has no MCP adapter, use the standard Python client with connections from `self.diagnosis_mcp_config()`. This example invokes one tool chosen by your model:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def invoke_connection(connection: dict, name: str, arguments: dict):
    async with streamablehttp_client(
        connection["url"], headers=connection.get("headers")
    ) as (read, write, _):
        async with ClientSession(
            read, write, **connection.get("session_kwargs", {})
        ) as client:
            await client.initialize()
            tools = await client.list_tools()
            # In your loop, give tools.tools to the model before choosing a call.
            # Each tool supplies name, description, and inputSchema.
            if name not in {tool.name for tool in tools.tools}:
                raise ValueError(f"Unknown tool: {name}")
            result = await client.call_tool(name, arguments=arguments)
            return result
```

The snippet shows one invocation with a tool name and arguments chosen by your model. In a full loop, discover tools across the returned connections, retain the mapping to each server, and keep client sessions open. Feed `result.content` and `result.isError` back to the model before its next turn. Choose arguments from the discovered schemas rather than hardcoding a topology-specific host or address.

For submission, load connections with `agent.utils.mcp_client.session_mcp_config("submission")` and invoke `submit` with the answer selected from the frozen report and catalogs. Raise on `result.isError`; a failed tool call does not record a valid answer.
