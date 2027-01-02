# SADE community agent

Run Symptom-Aware Diagnostic Escalation (SADE) on a link failure to see how Claude Code chooses a troubleshooting procedure from the symptoms it observes.

## Install

[Set up a sandbox](../../operations/agent-sandbox.md) and [configure a model](../../operations/configuration.md) that supports the Anthropic Messages API. NIKA installs Claude Code and the Claude Agent SDK in the sandbox.

Choose one provider in `config/nika.yaml` and store its key in `.env`.

| `agent.provider` | Key |
| --- | --- |
| `anthropic` | `ANTHROPIC_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |
| `custom` | `NIKA_CUSTOM_API_KEY` if required by [your endpoint](../agent-reference.md#custom-endpoint-compatibility) |

## Run

```shell
uv run nika agent run -a community.sade --problem dc_clos_s_link_down
```

Open the session in [Inspect](../../operations/session-inspect.md) and compare the tool results, diagnosis and [root-cause score](../../benchmarks/root-cause-evaluation.md).

---

Use the following details to interpret the timeline or cite the method in your research.

## How it works

[SADE](../../../src/agent/community/sade/agent.py) starts with a broad assessment, follows the symptoms and expands its search when the evidence is inconclusive. With `agent.enable_skills` enabled, it uses [its own skills](../../../src/agent/community/sade/.claude/skills/) and [index](../../../src/agent/community/sade/.claude/CLAUDE.md). See the [diagnosis prompt](../../../src/agent/community/sade/prompts/) for the workflow.

Halfway through the [step budget](../agent-reference.md#step-limit), a reminder asks SADE to report once it has conclusive evidence. During structured submission, a second Claude Code session selects root causes from the frozen report and catalogs using only the task MCP server.

## Cite the method

The paper ["SADE: Symptom-Aware Diagnostic Escalation for LLM-Based Network Troubleshooting"](https://arxiv.org/abs/2605.04530) describes the method.

If you use SADE in academic research, please cite the paper.

```bibtex
@misc{sade2026,
  title         = {SADE: Symptom-Aware Diagnostic Escalation for LLM-Based Network Troubleshooting},
  year          = {2026},
  eprint        = {2605.04530},
  archivePrefix = {arXiv},
  primaryClass  = {cs.NI},
  url           = {https://arxiv.org/abs/2605.04530}
}
```
