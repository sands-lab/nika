# How NIKA evaluates an agent

NIKA scores a structured answer against the failures in the running network. Choose who turns the diagnosis report into that answer before you [start the benchmark](benchmark-configuration.md).

## Diagnosis and submission

During diagnosis the agent investigates the network with MCP tools and writes a report. NIKA then freezes the report and closes access to network tools. Submission uses only the report, the available fault types and the resource catalog.

| Goal | Set `agent.submission.mode` in `config/nika.yaml` |
| --- | --- |
| Evaluate the complete agent or submit to the leaderboard | `structured` (default). The agent submits its own [answer](root-cause-evaluation.md#submit-a-diagnosis). |
| Compare diagnosis reports using the same independent models | `unstructured`. NIKA maps each report to an answer. These runs cannot enter the leaderboard. |

The [step limit](../agents/agent-reference.md#step-limit) applies separately to diagnosis and structured submission for sandboxed agents. Mapping calls use the remaining time under `agent.timeout_sec` and consume no agent steps. The native Oracle and mock agents submit their own structured answers.

### Several mapping models

To require two of three independent models to agree, set each provider's [API key](../operations/agent-sandbox.md#api-keys) on the NIKA host and merge these settings into `config/nika.yaml`. Each model sees the same frozen report and catalogs. None sees the ground truth.

```yaml
agent:
  submission:
    mode: unstructured
    min_agreement: 2
    mappers:
      - provider: anthropic
        model: claude-opus-5-5
      - provider: custom
        model: Qwen/Qwen3.6-35B-A3B-FP8
        base_url: http://localhost:8000/v1
      - provider: openai
        model: gpt-5-mini
```

Each mapper casts one vote for a complete answer. Two models must agree on the anomaly decision and the entire set of root causes in this example. If all three disagree, NIKA records no submission.

With multiple samples, a mapper chooses its most frequent valid answer, breaking ties by sample order. Each invalid sample gets one corrective retry. A mapper without a valid answer abstains. Ties across mappers go to the answer with the highest individual supporter weight, then the earliest supporter in the list.

### One mapping model

For one model, replace `mappers` and `min_agreement` with `provider` and `model` under `agent.submission`. See [agent settings](../operations/configuration.md#agent-settings) for custom endpoints, sample counts and weights.

## When a trial counts

Check `outcome` and `score_status` in the trial's `run.json`. A trial with a valid submission (and a clean schedule, when scheduled) counts as `success` and is graded by the engine.

- **Finished without a valid submission (`agent_failed`):** once the trial is ready, `nika.jsonl` records `agent_start`, and `messages.jsonl` shows real model or tool activity (or a frozen diagnosis), a trial without a valid submission counts as `agent_failed` when:
  - The agent finishes without writing a valid submission.
  - The agent CLI exits with a nonzero non-signal code (for sandboxed runners, only when the runner also reported an exception).
  - The agent hits `max_steps` without producing an assistant report.
  - The agent produces no output or a whitespace-only report.
  - The agent exhausts `agent.timeout_sec` or `--case-timeout` outside a model-dominated wait.
  - The model rejects the context as too long (excluding a `max_tokens` misconfiguration where requested output tokens alone fill the context window).

  The trial's `score_status` then decides scoring and resume. With `no_submission`, the trial scores zero and `--resume` skips it. With `infra_error`, recorded when the error shows an infrastructure cause, the scores stay `null` and `--resume` retries the trial.

- **Retried on `--resume` (`endpoint_failed`, `infra_failed`, or incomplete):** setup or schedule failures, model endpoint errors (including timeouts while waiting on a model call that took at least 80% of agent wall time), sandbox disconnects or worker crashes, `max_tokens` misconfigurations, and empty reports with no model or tool activity in `messages.jsonl`. These stay ungraded and are cleaned and retried when you [resume the run](benchmark-configuration.md#release-runs-and-retries).

See [trial outcomes and worker exits](../operations/cli-reference.md#trial-timeouts-and-worker-exits) and [trial `score_status`](root-cause-evaluation.md#trial-score_status) for recovery actions, and [counted agent failures](../../specs/benchmark-contracts.md#counted-agent-failures) for the full precedence rules. A missing grade on a finished trial can be recovered from the saved trial.

```shell
uv run nika eval summary --result_dir results/my-run
```

Read the [primary mean and submission rate](root-cause-evaluation.md#aggregate-leaderboard-and-nika-eval-summary) together. A high average over answered trials can hide frequent failures to submit. [Validity flags](leaderboard-submission.md#warning_run_validity) can affect leaderboard eligibility even when scores are unchanged.

## Optional review

To review completed sessions with an LLM, configure `nika.judge` in [run settings](../operations/configuration.md#nika-settings) and run the command below. This review sends the trace and ground truth to the judge and may incur provider charges. It has no effect on benchmark or leaderboard scores.

```shell
uv run nika eval judge --result_dir results/my-run
```
