---
scope:
  - src/nika/evaluator/**
  - src/nika/agents/oracle/**
  - src/nika/workflows/benchmark/_oracle_worker.py
  - src/nika/failures/rca/models.py
tests:
  - tests/nika/evaluator/test_scoring.py
  - tests/benchmark/test_score_reply.py
  - tests/leaderboard/test_e2e_release_pack.py
  - tests/leaderboard/test_release_aggregation.py
  - tests/benchmark/test_agent_session_boundary.py
status: implemented
---

# Release scoring and reference diagnosis

Part of the [benchmark release contracts](../benchmark-contracts.md). The [versioning policy](../../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

The engine owns the rubric and returns `Scores` (`scoring_id`, `status`, named numeric metrics, and optional failure reason). The frontend verifies `scoring_id` against the release manifest and keeps host token/tool counters and trial status separate so a scorer cannot overwrite them.

<a id="SCORE-VERSION-1"></a>
**SCORE-VERSION-1.** Offline evaluation and recovery pass the recorded benchmark version to `score` because a fresh engine has no live trial state. Use the trial's `benchmark_version`, falling back to ground truth and then the enclosing run. Submission audits pass the resolved package version to every grade. Checked by: `tests/benchmark/test_score_reply.py`.

<a id="SCORE-AGG-1"></a>
**SCORE-AGG-1.** The manifest selects `scoring.leaderboard_primary` and `scoring.aggregation` (`trial` divides by expected trial count; `task` averages repeats within each task before averaging eligible tasks). Engines may add metrics without changing the package schema; a scored trial missing a required primary metric fails validation, and unsubmitted trials contribute zero. Changing an existing rubric or primary metric requires a new release. Checked by: `tests/leaderboard/test_e2e_release_pack.py`.

## Diagnosis metrics

<a id="SCORE-RCA-1"></a>
**SCORE-RCA-1.** The [working scorer](../../src/nika/evaluator/scoring.py) evaluates anomaly detection independently of predicted root causes using [canonical resource IDs](../../src/nika/failures/rca/models.py) and distinct predicted `(resource_id, fault_type)` pairs. Invalid anomaly decisions score zero for detection, malformed predicted causes score zero for cause metrics, and malformed ground truth fails grading. Checked by: `tests/nika/evaluator/test_scoring.py`.

| Metric | Match rule |
| --- | --- |
| Joint RCA | Maximum one-to-one matching between predicted pairs and true occurrences with identical fault type; a resource matches itself, and a predicted interface also matches its node or a link containing that interface. |
| Localization | Maximum one-to-one matching between distinct predicted resources and distinct equivalence sets of true locations, ignoring fault type. |
| Fault type | Sum over fault types of `min(distinct predicted pairs, true occurrences)`. |

Normally each distinct ground-truth pair is one occurrence. For failures with `root_cause_resource_match = "any"`, alternatives group by fault type and nonempty `group_id` (or consecutive ungrouped pairs within a fault type), contributing at most one match per group while extra predictions stay in the precision denominator. Precision, recall, and F1 divide by predicted and expected counts (zero denominator yields zero, except empty predictions with explicit healthy decision and empty ground truth yield full credit), rounded to four decimal places; `rca_accuracy` and `localization_accuracy` equal their recalls.

<a id="SCORE-RCA-2"></a>
**SCORE-RCA-2.** Keep historical scoring inside pinned release engines. Task-based headlines include core and healthy tasks eligible for each objective (absent `objectives` means all three standard objectives apply), and optional vendor deltas compare matched twin and core means with fault-type-clustered confidence intervals. Checked by: `tests/nika/evaluator/test_scoring.py`, `tests/benchmark/test_score_reply.py`, `tests/nika/workflows/test_eval_report.py`, `tests/leaderboard/test_release_aggregation.py`.

## Reference diagnosis

The [Oracle](../../src/nika/agents/oracle/agent.py) is a trusted reference solver that uses recorded injection evidence to decide what to query through ordinary diagnosis MCP tools; ordinary harnesses never receive injection metadata or expected answers.

A pinned release runs the Oracle from the same engine image as the injector. [`workflows/benchmark/engine_lifecycle.py`](../../src/nika/workflows/benchmark/engine_lifecycle.py) invokes [`workflows/benchmark/_oracle_worker.py`](../../src/nika/workflows/benchmark/_oracle_worker.py) inside the running engine container by container ID, passing gateway credentials over stdin; a failed invocation ends that attempt without substituting the frontend's own plan. `--oracle` preview uses the same image.

<a id="SCORE-ORACLE-1"></a>
**SCORE-ORACLE-1.** For scheduled diagnosis, `_oracle_worker.py` signals readiness on stdout and waits for the frontend release byte on stdin after the readiness callback returns. Missing handshakes or malformed replies yield `infra_failed`, while valid pre-readiness failures are preserved. Bound exit wait after the final reply, and close pipes and reap the worker on cancellation or stall. Checked by: `tests/benchmark/test_agent_session_boundary.py`.

<a id="SCORE-ORACLE-2"></a>
**SCORE-ORACLE-2.** Pass the selected engine API version into the [Oracle subprocess](../../src/nika/workflows/benchmark/_oracle_worker.py) before its first request. A historical client without a version parameter can only serve v1. The worker's client is checked independently of the default. Checked by: `tests/benchmark/test_protocol_negotiation.py`.
