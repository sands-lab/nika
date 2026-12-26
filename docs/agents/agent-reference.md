# Agent configuration and telemetry reference

Check which harnesses your installation provides and which settings you can override for a run.

```shell
uv run nika agent list
uv run nika agent run --help
```

For a first run, [choose an agent](agent-implementations.md) or [register your own harness](custom-agents.md).

---

Use this reference to compare providers, configure limits and interpret the recorded steps and tool calls.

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
| `community.sade` | Claude Agent SDK with a built-in skill library | Sandbox, `shell` template | SADE library |

The [shared skill library](agent-skills.md) starts empty. [SADE](community/sade.md) includes its own library. Two deterministic agents read the ground truth and run in the NIKA process. Use `mock` to test the pipeline and [`oracle`](../benchmarks/oracle-solver.md) to check task solvability. Exclude both from model comparisons.

## Shared run contract

The agent investigates through diagnosis tools and returns a written report. After NIKA freezes the report, submission can use only the report, fault ontology and resource catalog. Choose who interprets the report with `agent.submission.mode`.

| Mode | Who answers | Use it for |
| --- | --- | --- |
| `structured` (default) | The agent's submission worker uses the `submit` tool. A harness without its own worker gets the LangGraph worker. | Scoring the complete agent, including how it selects the answer. Required for leaderboard packages. |
| `unstructured` | One or more separate models configured in `agent.submission` [vote on a structured answer](../benchmarks/evaluation-pipeline.md). | Comparing diagnoses under the same submission models. |

The session result directory contains the trace in `messages.jsonl` and any accepted answer in `submission.json`. See [root-cause scoring](../benchmarks/root-cause-evaluation.md) for the answer format and the [integration contract](../../specs/agent-integration.md#diagnosis-and-submission) for phase transitions and failed diagnoses.

## Run settings

Configure shared values in `config/nika.yaml`. Where a flag is available, use it on `nika agent run` to override one setting.

| CLI flag | Configuration key | Schema default |
| --- | --- | --- |
| `-a`, `--agent` | `agent.type` | `byo.langgraph` |
| `-p`, `--provider` | `agent.provider` | `openai` |
| `-m`, `--model` | `agent.model` | None |
| `-n`, `--max-steps` | `agent.max_steps` | `20`. See [Step limit](#step-limit). |
| (run config only) | `agent.timeout_sec` | `1800` seconds for the whole run. Set `0` to disable it. |
| (run config only) | `agent.fixed_model` | `false`. Enable to require the configured model on every sandbox generation request. |
| (run config only) | `agent.tool_call_limits` | `{}`. Set a nonnegative limit for `diagnosis` or `submission` or both. |
| (run config only) | `agent.enable_skills` | `true`. Load [skills](agent-skills.md) on supported harnesses. |
| (run config only) | `agent.max_tokens` | `8192` output tokens per model response, for every LLM agent except `cli.codex`, `sdk.codex_sdk`, and `community.sade` |
| `-e`, `--reasoning-effort` | `agent.reasoning_effort` | `medium` for built-in harnesses. See [Reasoning effort](#reasoning-effort) |
| `--base-url` | `agent.base_url` | None |

See [Run configuration](../operations/configuration.md) for precedence, defaults, and validation rules.

### Model and tool restrictions

A harness may use another model for subtasks. Enable `agent.fixed_model` for a single-model comparison. The sandbox proxy then checks that each generation request's `model` matches the configured name exactly. Other allowed requests are `GET`, `HEAD` and `POST` to the token-counting endpoint ending in `/messages/count_tokens`.

A single generation can trigger several tool calls. Set `agent.tool_call_limits` to bound them separately. For example, `{diagnosis: 50, submission: 2}` allows up to 50 diagnosis tool calls and two submission tool calls across all connections and servers. Omit a phase to leave it uncapped. A zero submission limit blocks even `submit`. On published 0.1.0 and 0.2.0 engines, all agents must leave `agent.tool_call_limits` empty because these engines reject per-phase tool-call limits.

The gateway charges each permitted tool invocation before executing it, including calls that return errors. Listing tools and calls denied by access policy consume no budget. A call beyond the limit returns `primitive_tool_budget_exhausted`.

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

Find the refusal in `model_calls.jsonl` using [Inspect](../operations/session-inspect.md). Check earlier requests in the same run and phase. If the session contains multiple runs, use the start and end timestamps in `nika.jsonl`. Open the full file in the session result directory if the preview is truncated.

If completed responses spent the budget, debug with a larger `--max-steps` in a new `--result_dir`. Repeat the original task and settings. In a batch, use [`--task-id`](../operations/cli-reference.md#task-ids) to select the trial. For a manually staged environment, recreate the session with the original failure and traffic and close it after the run.

A debugging run leaves the original score unchanged. A completed `no_submission` trial scores zero. For a pending trial, check [when a trial counts](../benchmarks/evaluation-pipeline.md#when-a-trial-counts) and the [batch recovery instructions](../operations/cli-reference.md#rerun-infra-error-trials) before using `--resume` with the original settings.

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

[Inspect](../operations/session-inspect.md), `eval_metrics.json` and `nika eval summary` prefer the host's `model_calls.jsonl`. Counts can differ for older or incomplete runs.

- **Missing proxy log.** Inspect estimates steps from the transcript. The summary prefers stored metrics. The evaluator counts distinct main-agent replies for Claude Code and may have no count if reply IDs are missing.
- **Older proxy log.** Without completion status, each HTTP 2xx generation response counts, including interrupted replies.
- **Unreadable model or tool log.** The evaluator omits step, token and tool metrics. If the summary fails, select readable sessions with repeated `--session_id` flags and export to a new `--output` path.
- **Unreadable ground truth.** The evaluator records `steps` as `null`. Inspect and the summary can still show a count.

## Providers

Store [provider keys](../operations/agent-sandbox.md#authentication) in `.env`. Use `ANTHROPIC_API_KEY` for Anthropic API access and `NIKA_CUSTOM_API_KEY` for custom endpoints that require authentication. Set the custom endpoint URL with `--base-url`, `nika config set agent.base_url=...`, or YAML.

| Agent family | Providers |
| --- | --- |
| `byo.langgraph`, `byo.mcp_agent`, `byo.autogen`, `cli.opencode` | `openai`, `anthropic`, `deepseek`, `custom` |
| `cli.codex`, `sdk.codex_sdk`, `cli.dsh` | `openai`, `deepseek`, `custom` |
| `cli.claude`, `sdk.claude_sdk`, `community.sade` | `anthropic`, `deepseek`, `custom` |

### Custom endpoint compatibility

With `provider: custom`, set `agent.base_url` to the API root, usually ending in `/v1`. Check the API required by your harness.

| Harness | Generation endpoint |
| --- | --- |
| `cli.codex`, `sdk.codex_sdk` | `/v1/responses` |
| `cli.claude`, `sdk.claude_sdk`, `community.sade` | `/v1/messages` |
| Other built-in model harnesses | `/v1/chat/completions` |

For Claude agents, NIKA strips the trailing `/v1` before the Anthropic client appends `/v1/messages`. An HTTP 404 on the initial route check stops launch. See [sandbox troubleshooting](../operations/agent-sandbox.md) for connectivity and credentials.

## Reasoning effort

The built-in harnesses below default to `medium`. Accepted configuration levels for `-e` and `agent.reasoning_effort` are `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`. SADE and added agents receive the configured value, which can be unset. NIKA records the effective value in the session, benchmark `run.json`, and leaderboard package identity.

| Harness | Reasoning effort |
| --- | --- |
| `byo.langgraph`, `byo.autogen` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` |
| `cli.codex`, `sdk.codex_sdk` | `none`, `minimal`, `low`, `medium`, `high`, or `xhigh` |
| `byo.mcp_agent` | `none`, `low`, `medium`, or `high` |
| `cli.claude`, `sdk.claude_sdk` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`; Claude Code `--effort` maps `minimal` to `low`. |
| `cli.opencode` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`; OpenCode `--variant` maps `xhigh` to `max`. |
| `cli.dsh` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`; DeepSeek Harness supports `low`, `high`, and `max`, mapping `minimal` to `low`, `medium` to `high`, and `xhigh` to `max`. |

For Claude Code, OpenCode, and DeepSeek Harness, `none` omits the setting. With `custom`, `byo.langgraph` sends `reasoning_effort` only for `low`, `medium`, and `high`. With `deepseek`, `byo.langgraph` and `byo.mcp_agent` omit the setting.

## Sandbox credentials and dependencies

Codex agents accept an OpenAI API key or a ChatGPT login. Claude agents accept an Anthropic API key or a Claude login. Complete the [subscription login](../operations/agent-sandbox.md#subscriptions) on the NIKA host before using a subscription. Both families also support DeepSeek and compatible custom endpoints.

The sandbox installs each agent's pinned Python packages. Docker Sandboxes uses [host-cached wheels](../operations/agent-sandbox.md#agent-packages-optional-offline-wheels) by default. E2B uses [templates](../operations/agent-sandbox.md#e2b-templates).

## Trace event contract

If your harness records model calls, log the usage for each reply. For a provider that reports a running total, subtract the previous total first. See the [trace fields](../../specs/agent-integration.md#trace-event-contract) for examples of what to record.

## Custom agent integration

[Integrate a custom agent](custom-agents.md) with `async diagnose(task_description: str) -> str`. The [standalone SDK](custom-agents.md#debug-a-harness-without-a-network-environment) runs that entry point locally. A custom constructor calls `super().__init__(session_id, ...)` to initialize the [run settings](../../specs/agent-integration.md#discovery-and-launch).

The default `submit(diagnosis_report, context)` uses the configured model and provider. A harness without a provider needs its own `submit` implementation or `unstructured` mode. In an override, implement `async def submit(self, diagnosis_report: str, context: dict) -> str`. Choose resource IDs from `context["resources"]` and fault types from `context["fault_ontology"]` based on the frozen report. Send the answer through the [task MCP client](#python-mcp-client).

## Custom agent registration

For a harness in its own repository, use [the external project walkthrough](custom-agents.md#agents-in-their-own-project). Register it with `nika agent add <project>` to save its name in `config/agents.yaml`. To run an importable class with default settings, pass `-a module.path:ClassName` instead. NIKA must be able to find the module on its Python search path.

NIKA copies the project import root (the project or its `src/` directory) into the sandbox. See [discovery and launch](../../specs/agent-integration.md#discovery-and-launch) for name resolution and constructor arguments.

### Manifest fields

`nika agent add` reads `nika-agent.yaml` from the project directory.

| Field | Default | Meaning |
| --- | --- | --- |
| `id` | required | Name for `-a`. Lowercase letters, digits, `.`, `_`, `-`; reserved names include built-in IDs and the `custom.` prefix. |
| `class` | required | `module.path:ClassName` of the harness. |
| `providers` | all | Providers accepted by CLI and YAML validation. |
| `credential_family` | `openai` | For `deepseek` and `custom`, choose `openai` or `anthropic` to match your client. Official providers always use their own credentials. |
| `subscription` | `false` | Whether the harness supports a subscription login. |
| `supports_max_tokens` | `true` | Whether `agent.max_tokens` applies and is recorded for the run. |
| `default_model` | none | Model used by runs and `nika agent check` when you omit both `-m` and `agent.model`. |
| `sandbox` | none | Sandbox definition, described below. |

If you move the project, run `nika agent add` with its new path. If registration fails, NIKA keeps the previous path for that ID.

### Sandbox definition

Set `sandbox` in the manifest to choose a template, install dependencies or allow downloads from extra hosts during setup.

```yaml
sandbox:
  base: shell                      # shell (default), claude, or codex
  install: ["nooa[mcp]==0.0.10"]   # default: [project].dependencies
  egress: [download.pytorch.org]   # reachable during setup only
```

NIKA installs its pinned `langgraph` dependencies first. Use `install` to replace `[project].dependencies` for the sandbox. Use one requirement per entry and pin versions for repeatable runs. Set `install: []` to skip extra packages. If the default Python version falls outside `[project].requires-python`, NIKA selects a matching interpreter.

Docker Sandboxes allows `egress` hosts during setup. E2B installs packages in the template and ignores `egress`. During diagnosis your agent can reach the session MCP gateway and model proxy. See [network egress](../operations/agent-sandbox.md#how-sandboxes-stay-isolated).

## Python MCP client

If your framework has no MCP adapter, use the standard Python client with connections from `self.diagnosis_mcp_config()`. This example invokes one tool chosen by your model.

```python
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def invoke_connection(connection: dict, name: str, arguments: dict):
    async with httpx.AsyncClient(
        headers=connection.get("headers"), timeout=httpx.Timeout(30, read=300)
    ) as http:
        async with streamable_http_client(connection["url"], http_client=http) as (
            read,
            write,
            _,
        ):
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

In a full loop, discover tools across the returned connections, retain the mapping to each server, and keep client sessions open. Feed `result.content` and `result.isError` back to the model before its next turn. Choose arguments from the discovered schemas and the current topology.

For submission, load connections with `agent.utils.mcp_client.session_mcp_config("submission")` and invoke `submit` with the answer selected from the frozen report and catalogs. Raise on `result.isError`. After a successful call, return the response text from your method, for example `return result.content[0].text` for a text response. Returning `None` fails the worker.
