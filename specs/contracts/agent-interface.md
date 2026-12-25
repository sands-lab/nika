---
scope:
  - src/nika/mcp/**
  - src/nika/agents/mcp_config.py
  - src/nika/evaluation/report_mapper.py
  - src/nika/utils/agent_session_id.py
tests:
  - tests/nika/service/mcp_gateway/test_access.py
  - tests/nika/service/mcp_gateway/test_routes.py
  - tests/nika/service/mcp_gateway/test_gateway_runtime.py
  - tests/benchmark/test_engine_service.py
  - tests/nika/utils/test_agent_session_id.py
status: implemented
---

# C. Agent interface

Part of the [benchmark release contracts](../benchmark-contracts.md). The [versioning policy](../../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

The release engine owns the task description, MCP tools and schemas, phase rules, diagnosis access policy, tool output limits, answer format, resource and fault catalogs, and telemetry. The tool output limit belongs to each release's engine; the current engine limits tool result text to 10,000 characters outside truncation notes (see [Tool output limit](../../docs/agents/mcp-servers.md#tool-output-limit)). Harness discovery, workspace schemas, proxy accounting, and submission modes live in [Agent integration](../agent-integration.md).

<a id="C-GATEWAY-1"></a>
**C-GATEWAY-1.** Each trial owns its engine connection, server list, and gateway credentials, bound via [`agents/mcp_config.py`](../../src/nika/agents/mcp_config.py) and tested under overlapping trials. A gateway forwards a POST body only when it is one UTF-8 JSON-RPC message and, for `tools/call`, has a string tool name and an arguments object; anything else gets HTTP 400 with JSON-RPC error `-32600` before it reaches a tool, because the access policy, the call budget and `tool_calls.jsonl` depend on reading it. A gateway accepts only its bound session, keeps the phase token out of agent manifests and environment variables, and restores enclosing context on close even after a failed diagnosis. Checked by: `tests/benchmark/test_engine_service.py`, `tests/nika/service/mcp_gateway/test_gateway_runtime.py`.

<a id="C-ACCESS-1"></a>
**C-ACCESS-1.** [`decide_diagnosis_access`](../../src/nika/mcp/gateway/access.py) refuses container shell tools (`exec_shell`, `curl_web_test`, `iperf_test`, `active_tcp_probe`) on native routers (`iosxr`, `routeros`) with `native_cli_required`, directing callers to `iosxr_exec` or `routeros_exec`. Host tools pass caller values as program arguments rather than shell code ([`runtime/shared/shell.py`](../../src/nika/runtime/shared/shell.py): `curl_web_test` passes the URL as one argument after `--`; `iperf_test` passes `client_args` and `server_args` as quoted arguments). Router tools (`iosxr_exec`, `routeros_exec`, `srl_exec_cli`) reject newlines in `router_cli_argument` and pass one command as a single argument, and [`iosxr_exec`](../../src/nika/service/lab/iosxr_api.py) rejects `run` and `bash` commands (including abbreviations and `do` prefixes) that open a Linux shell. Checked by: `tests/nika/service/mcp_gateway/test_access.py`, `tests/nika/runtime/test_shell_history.py`.

<a id="C-SUBMIT-1"></a>
**C-SUBMIT-1.** When diagnosis returns a report, the frontend sends one phase-transition request to the trial's `gateway_url` with `X-Session-Id: <agent session ID>` and `NIKA-Phase-Token: <phase token>` and JSON body `{"phase": "submission", "diagnosis_report": "<final report>"}`. The [gateway](../../src/nika/mcp/gateway/app.py) and [`mcp/submission.py`](../../src/nika/mcp/submission.py) freeze the first diagnosis report exactly once (returning HTTP 403 on mismatched session or invalid phase token, and returning the original frozen report on retries), restrict access to the task server only, and return `submission_context` (`diagnosis_report`, `fault_ontology` entries with `id`, `description`, and `owner_kind` from [`failures/ownership.py`](../../src/nika/failures/ownership.py), and `resources` entries with `id` and `kind`; see [Submit a diagnosis](../../docs/benchmarks/root-cause-evaluation.md#submit-a-diagnosis)). Concurrent freeze requests produce one event, appended records stay separated even without a trailing LF, and mirror offsets advance only after writes succeed. All readers of `messages.jsonl` use physical LF/CRLF boundaries via [`nika.utils.trace_events`](../../src/nika/utils/trace_events.py), preserving U+0085, U+2028, and U+2029 inside JSON strings. Checked by: `tests/nika/service/mcp_gateway/test_routes.py`.

In structured mode, the frontend passes `submission_context` to the submission worker, which calls `submit`. In unstructured mode, the frontend runs [`ReportMapper`](../../src/nika/evaluation/report_mapper.py) (owning the mapping prompt, model client, and submission traces) and calls `submit` on the engine's task server with the chosen answer. Only the engine validates and records `{is_anomaly, root_causes}` in `submission.json`.

<a id="C-SESSION-1"></a>
**C-SESSION-1.** A trial maintains two distinct session IDs: the host `session_id` (which embeds the task ID and environment/failure names) and a fresh, opaque, path-safe, HTTP-header-safe `agent_session_id` generated via [`make_agent_session_id()`](../../src/nika/utils/agent_session_id.py). The engine persists the mapping in its session store (passing the handle through the trial record for remote execution), and the frontend rejects blank or identifying handles before starting the gateway or sandbox. Checked by: `tests/nika/utils/test_agent_session_id.py`.

```mermaid
flowchart LR
    T["Trial session ID<br/>&lt;task ID&gt;__t01__r&lt;hash&gt;<br/>(names environment and failure)"]
    A["Agent session ID<br/>20261117-130215-a-9c41e7<br/>(random)"]
    R[("Session record<br/>stores both IDs")]
    Agent[Agent]
    GW[Engine's MCP gateway]
    Lab[Environment and trial directory]
    T --> R
    A --> R
    R -- "agent session ID only" --> Agent
    Agent -- "requests carry agent session ID" --> GW
    GW -- "looks up trial session ID" --> R
    GW -- "uses trial session ID" --> Lab
```
