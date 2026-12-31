# Configure agent skills

Give a coding agent a reusable procedure for checking a suspected link failure. A skill is a directory with a `SKILL.md` file containing a name, a description and instructions. **The shared skill library starts empty.** Enabling skills makes the procedures you add available to supported harnesses.

## Add a link check

Create `src/agent/skills/skills/check-link/SKILL.md` in your checkout.

```markdown
---
name: check-link
description: Check interface state and counters when traffic stops on one path.
---

# Check the affected link

1. Identify the two interfaces from the available topology and observations.
2. Inspect interface state and counters at both ends with the available device tools.
3. Compare the observations with the routing table and report the evidence.
```

For Claude Code, include the skill name and its trigger in the [shared index](../../src/agent/skills/.claude/CLAUDE.md). Set `agent.enable_skills` to `true` in [your run configuration](../operations/configuration.md). Use an agent and model you have [configured](agent-implementations.md), such as the Claude Agent SDK with an Anthropic model.

```shell
uv run nika agent run -a sdk.claude_sdk --problem dc_clos_s_link_down
```

Look for the skill name in the [session timeline](../operations/session-inspect.md). The model decides when to invoke it. If it overlooks the skill, make its description more specific about the symptoms.

---

Use this table to check which library a harness reads and what to look for in the trace.

## Supported agents

| Harness | Where it discovers skills | Invocation |
| --- | --- | --- |
| `cli.claude`, `sdk.claude_sdk` | `.claude/skills/` and `.claude/CLAUDE.md` | `Skill(skill="check-link")` |
| `cli.codex`, `sdk.codex_sdk` | `.agents/skills/` and `AGENTS.md` | `$check-link` or implicit selection |
| `cli.opencode` | `.opencode/skills/` | `skill` with `name: check-link` |
| `cli.dsh` | `.agents/skills/` and `AGENTS.md` | `skill` with `name: check-link` |
| [SADE](community/sade.md) | Its [own library](../../src/agent/community/sade/.claude/skills/) in the SADE package | Claude Code's `Skill` tool |

The built-in LangGraph, mcp-agent and AutoGen harnesses do not load the shared library. An [external harness](custom-agents.md#retrieval-and-memory) manages its own retrieval and memory.

## Default skill library

Add procedures once under [`src/agent/skills/skills/`](../../src/agent/skills/skills/). The Claude and Codex discovery paths point to that directory. OpenCode and DeepSeek Harness receive the same procedures in their workspaces. Keep supporting scripts next to their instructions so each skill can refer to them by relative path.

The [skill-loading check](../../tests/agent/fixtures/skills/skill-loading-check/SKILL.md) is a test fixture. See [agent tests](../development/testing.md#agent-tests) for how to exercise skill discovery.
