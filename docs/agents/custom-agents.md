# Integrate a custom agent

Run your own Python harness on a network incident by implementing one method. Your harness receives the task description and [MCP tools](mcp-servers.md), investigates the network and returns a written diagnosis. NIKA deploys the environment, freezes the report and scores the submitted answer.

## Agents in their own project

Keep your harness in its own repository. If `my_harness.py` already provides an asynchronous `investigate` function, save this adapter beside it as `investigator.py`. Adapt the call to your framework.

```python
from agent.base import DiagnosisAgent
from my_harness import investigate


class Investigator(DiagnosisAgent):
    async def diagnose(self, task_description: str) -> str:
        return await investigate(
            prompt=task_description,
            mcp_servers=self.diagnosis_mcp_config(),
            model=self.model,
            logger=self.message_logger(),
        )
```

Use `logger.log(event, payload)` to record real interactions in `messages.jsonl`. Log `llm_start` before generation and `llm_end` with the model, response text and usage for that call. Pair each `tool_start` with `tool_end` or `tool_error` using the same `tool_call_id`. Keep credentials and headers out of the trace. The runner records phase start and completion.

Pass `task_description` to your harness as the investigation prompt. NIKA supplies it for each call, including any follow-up after a scheduled network change. Use the URLs and headers from `diagnosis_mcp_config()` for this run. Read the model endpoint and credentials from the sandbox's `OPENAI_*` or `ANTHROPIC_*` variables.

Return a nonblank report naming the affected resources, likely causes and evidence, or explain why the network appears healthy. Include the evidence needed to interpret your conclusion. After NIKA freezes the report, the submission worker cannot query the network. Raise an exception if the investigation fails.

Put `nika-agent.yaml` and any `pyproject.toml` in the project root. Declare dependencies in `pyproject.toml` or the [sandbox settings](agent-reference.md#sandbox-definition). Choose a top-level module name such as `investigator`. NIKA reserves `agent` for the SDK.

```yaml
id: investigator
class: investigator:Investigator
```

For a working example, use the [investigator](../../sdk/python/example/investigator.py) and [manifest](../../sdk/python/example/nika-agent.yaml) in `sdk/python/example`. The investigator runs `ip -brief link` on `leaf_1` in the small Clos environment and records the MCP call and its output. It reports only that node’s interface state. Adapt the node and checks for other tasks.

With a [provider and sandbox configured](../operations/agent-sandbox.md), run these commands from the NIKA checkout. Replace `sdk/python/example` with your project directory when you switch to your own harness.

```shell
uv run nika agent add sdk/python/example
uv run nika agent run -a investigator --problem dc_clos_s_link_down
```

Open the [session viewer](../operations/session-inspect.md) to check the investigation and score. The same `diagnose` method works with both [submission modes](../benchmarks/evaluation-pipeline.md#diagnosis-and-submission).

- In `structured` mode, the agent's model uses the frozen report to select the affected resources and fault types. Override `submit` only if your framework supplies its own submission worker.
- In `unstructured` mode, NIKA sends the report to [independent mapping models](../benchmarks/evaluation-pipeline.md#several-mapping-models) and combines their answers. NIKA skips your `submit` method.

---

Use the following sections to debug a harness offline, add retrieval or memory, or develop a one-file agent.

## Debug a harness without a network environment

The [Python SDK](../../sdk/python/pyproject.toml) runs the same diagnosis entry point as the sandbox. Use a separate Python 3.12 or newer environment. The SDK and the full NIKA installation both provide the `agent` package.

From the NIKA checkout, copy the [example harness](../../sdk/python/example/preview.py) and [task](../../sdk/python/example/task.json) into a separate directory. The harness echoes the prompt without calling a model or MCP server. The minimal SDK has no runtime dependencies.

```shell
mkdir ../harness-check
cp sdk/python/example/preview.py sdk/python/example/task.json ../harness-check/
uv venv --python 3.12 ../harness-check/.venv
uv pip install --python ../harness-check/.venv/bin/python ./sdk/python
cd ../harness-check
AGENT_WORKSPACE="$PWD" .venv/bin/python -m agent.runtime diagnosis && cat report.json
```

Expect the task description in `report`. Use the report only after a successful exit. With `AGENT_WORKSPACE` set and `task.json` present, a retry clears the old report even if the task is invalid. Check stderr for setup errors and `messages.jsonl` for harness errors.

For your own harness, change `agent_class` and install its dependencies in the same environment. A live investigation needs the session’s MCP connections.

To test the default structured submission worker locally, install `'./sdk/python[submission]'` from the NIKA checkout in the same separate environment. The default worker needs a model. With `report.json`, a matching [submission_context.json](../../sdk/python/schemas/submission_context.schema.json) and an active task MCP connection in the workspace, run `.venv/bin/python -m agent.runtime submission`. See [custom submission](agent-reference.md#custom-agent-integration) for an override. For a scored run, use the [registered project](#agents-in-their-own-project).

The [workspace schemas](../../specs/agent-integration.md#workspace-files) describe the JSON exchanged with a worker in any language. The registered entry point is a Python class. It can delegate the investigation to another process.

## Check a failed run

- **No report** — Check the worker exit status and `agent_error`. Blank text and reports starting with `ERROR:` stop diagnosis.
- **Missing evidence** — Check the tool name, node, call budget and paired events. The preview and the example investigator make no model calls during diagnosis.
- **No structured answer** — Check that the frozen report matches the submission context exactly, including whitespace. The inherited worker needs the submission dependencies, a configured model and access to the task server. Verify that the server accepted `submit` in the session viewer. A returned string alone does not record an answer.

## Retrieval and memory

Your harness chooses which documents to retrieve, how to index them and which evidence to retain between model calls. For retrieval-augmented generation (RAG), place permitted reference material under the [project import root](agent-reference.md#custom-agent-registration). During diagnosis, the sandbox can reach the session's MCP gateway and model proxy. A setup-time download permission does not provide access to a remote index during diagnosis.

Keep trial-specific notes in the current workspace. Exclude held-out answers, other trials' traces and credentials from the project. Each scheduled follow-up starts a fresh worker with the previous provisional report in its prompt. Include evidence that may disappear after recovery.

## One-file agents

For a small harness inside a NIKA checkout, define a `DiagnosisAgent` subclass in `src/agent/custom/<name>.py` (it may extend a helper subclass in the same file, leaving one most-derived agent class). Run it with `-a custom.<name>`. Registration is automatic. See the [NOOA example](nooa-example.md) for a working implementation.

Declare any of these optional attributes as literal values on the class so NIKA can prepare the sandbox before importing your code.

| Attribute | What to specify |
| --- | --- |
| `dependencies` | A list of pip requirements. Pin versions for repeatable installation. |
| `requires_python` | An interpreter version constraint, such as `">=3.12,<3.14"`. |
| `providers` | A list of supported providers. Omitting it allows all [providers](agent-reference.md#providers). |

Files under `src/agent/` are visible inside the sandbox. Keep the benchmark name out of them, including comments. See [registration options](agent-reference.md#custom-agent-registration) for alternatives and the [agent integration contract](../../specs/agent-integration.md) for phase behavior and trace events.
