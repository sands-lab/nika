# Interpret a diagnosis score

Open the trial in the [session viewer](../operations/session-inspect.md) or compare `submission.json` with `ground_truth.json` in its [results directory](../operations/cli-reference.md#run-layout-and-artifacts). The benchmark engine that ran the task grades the answer. Compare agents on the same benchmark release.

## Submit a diagnosis

During [submission](evaluation-pipeline.md#diagnosis-and-submission), use the resource IDs and fault types supplied with the frozen report. In this example, the agent identifies a failed link between `pc1` and `router1`.

```json
{
  "is_anomaly": true,
  "root_causes": [
    {"resource_id": "link/pc1:eth0--router1:eth0", "fault_type": "link_down"}
  ]
}
```

List each diagnosed cause once. Unknown IDs are rejected. For a healthy network submit `{"is_anomaly": false, "root_causes": []}`.

## Score a submission

Read the metrics in `eval_metrics.json` to see where the diagnosis succeeded.

| Metric | What must match |
| --- | --- |
| `detection_score` | The anomaly decision. A correct decision scores 1. |
| `localization_f1` | The affected resources, regardless of the fault types. |
| `fault_type_f1` | The fault types, regardless of the resources. |
| `rca_f1` | Each fault type paired with the correct resource. |

A prediction can be more specific than the expected resource. An interface can match its node or a link that includes it. Naming a node alone misses an interface fault.

Each prediction can match at most one expected cause. For the link above, naming both endpoint interfaces with the correct fault type gives one match and one extra prediction. Precision is 1/2, recall is 1, and RCA F1 is 0.6667. A healthy task gets full credit only for the healthy answer shown above.

### Published release scoring

Releases `0.1.0` and `0.2.0` count distinct fault types and treat the two locations of `bgp_max_prefix_exceeded` as one. From release `0.3.0` onward and for [working tasks](benchmark-configuration.md#working-matrix), the engine counts repeated fault types by occurrence. If either location identifies the same occurrence, name just one. Extra predictions can reduce precision.

### Trial `score_status`

For a [completed trial](evaluation-pipeline.md#when-a-trial-counts), check `score_status` in its `run.json`.

| Status | Meaning | Next action |
| --- | --- | --- |
| `scored` | The engine graded the answer. | Inspect the metrics. |
| `no_submission` | The agent submitted no valid answer. The trial scores zero. | Review the trace. Resume skips this trial. |
| `infra_error` | Infrastructure failed before an answer was recorded. Scores are null. | Fix the problem and [resume](benchmark-configuration.md#release-runs-and-retries). |
| `grading_error` | The grade is unavailable. | Restore the scorer and [regrade the saved trial](#run-offline-eval). |

Resolve infrastructure and grading errors before [packaging results](leaderboard-submission.md). A cleanup error after submission preserves the recorded answer.

### Aggregate (leaderboard and `nika eval summary`)

For releases `0.1.0` and `0.2.0`, the primary score is mean RCA F1 over all expected trials. Each missing or unscored trial contributes zero. A filtered summary uses only the included sessions. Releases that average by task, starting with `0.3.0`, first average repetitions within each eligible task and report optional vendor comparisons separately.

Read `submission_rate` alongside the conditional mean over scored trials. If one trial scores 1 and two receive `no_submission`, the primary mean and submission rate are both 1/3. The conditional mean is 1.

### Run offline eval

To see existing scores, run `uv run nika eval summary --result_dir results/my-run`. To replace the saved metrics for every closed trial, regrade first.

```shell
uv run nika eval metrics --result_dir results/my-run
uv run nika eval summary --result_dir results/my-run
```

If regrading stops because the recorded engine image is missing, restore that image and retry. Use the [CLI filters](../operations/cli-reference.md#nika-eval) to select a single session.
