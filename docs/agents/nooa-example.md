# NOOA agent example

Run [NOOA](https://github.com/NVIDIA-NeMo/labs-OO-Agents) on a data center incident to see an agent write and execute Python that queries the network. The [complete harness](../../src/agent/custom/nooa.py) runs as `custom.nooa` and is a working example of a [one-file agent](custom-agents.md#one-file-agents).

## Run it

Configure a [sandbox](../operations/agent-sandbox.md) and an OpenAI or [OpenAI-compatible model](agent-implementations.md#use-a-self-hosted-model). Use API credentials for this harness. NIKA installs NOOA and its dependencies in the sandbox.

```shell
uv run nika agent run -a custom.nooa --problem dc_clos_s_link_down
```

Open the session in [Inspect](../operations/session-inspect.md) and compare the tool results with the diagnosis report and the recorded score.

---

Use the following details when adapting the harness to another framework.

## How the harness investigates

| Component | Purpose |
| --- | --- |
| `NetworkInvestigator.investigate` | Lists tools before the first model turn so that the generated Python can call them by name. |
| `NooaAgent.diagnose` | Connects to the session's MCP servers, selects the configured model and starts the investigation. |
| `_trace_tool_calls` and `_trace_llm_turns` | Record tool calls and model replies in the [session trace](../../specs/agent-integration.md#trace-event-contract). |
| `max_iterations` and `GenerationError` | Apply the [step limit](agent-reference.md#step-limit) and preserve the last available model text when the iteration budget runs out. |

The model writes the code represented by the ellipsis in `NetworkInvestigator.investigate`. Keep the [dependency and Python constraints](../../src/agent/custom/nooa.py) with the harness when adapting it.
