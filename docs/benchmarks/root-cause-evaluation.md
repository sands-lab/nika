# Root-cause ground truth and scoring

This reference is for maintainers who define failures, integrate troubleshooting agents, or evaluate submissions. It specifies the resource catalog, ground-truth format, submission contract, scoring, and benchmark label materialization.

Implementation: [`rca/models.py`](../../src/nika/problems/rca/models.py) defines the data model; [`rca/inventory.py`](../../src/nika/problems/rca/inventory.py) builds the resource catalog; [`base.py`](../../src/nika/problems/base.py) derives ground truth; [`ownership.py`](../../src/nika/problems/ownership.py) defines submission owner-kind policy; [`task_server.py`](../../src/nika/mcp/servers/common/task_server.py) validates submissions; [`scoring.py`](../../src/nika/evaluator/scoring.py) computes metrics; [`migrate.py`](../../src/nika/workflows/benchmark/migrate.py) materializes labels in benchmark YAML.

## Root-cause contract

NIKA represents an injected fault with one or more `(resource_id, fault_type)` pairs. A symmetric fault can list equivalent resources for the same occurrence.

- `resource_id` identifies a root-cause resource in the environment's catalog.
- `fault_type` is a registered failure ID such as `link_down` or `bgp_asn_misconfig`. The task MCP server returns the accepted values from `list_avail_problems()`.

The resource catalog uses these canonical IDs:

| Resource kind | ID format | Example |
| --- | --- | --- |
| Node | `node/{name}` | `node/pc1` |
| Interface | `interface/{node}/{interface}` | `interface/pc1/eth0` |
| Link | `link/{sorted node:intf joined by --}` | `link/pc1:eth0--router1:eth0` |
| Kubernetes object | `k8s/{kind}/{namespace}/{name}` | `k8s/NetworkPolicy/word-ns/default-deny-ingress` |

Owner kind follows the mutated catalog object. Controller-side cable faults (`link_down`, `link_flap`, `link_packet_corruption`) use the undirected link TP set. Interface removals, egress hooks, and queueing faults stay on `interface/...`.

Benchmark YAML stores the parsed resource fields (`kind` / `node` / `name`, or the k8s fields) plus `fault_type`. NIKA derives `resource_id` from those fields when it scores, injects, or accepts a submit. Agent submissions may send either `resource_id` or the same resource fields; `submit` always writes the constructed `resource_id`.

```yaml
root_causes:
  - resource:
      kind: link
      name: pc1:eth0--router1:eth0
    fault_type: link_down
```

Healthy ground truth uses `is_anomaly: false` and an empty `root_causes` list. Benchmark YAML may include `problem: healthy` rows for healthy control tasks; those rows skip injection and persist the same healthy ground truth. A multi-fault task records the root-cause resources for each injected failure. A failure normally labels the resource the injector mutates. A symmetric failure can also label an equivalent endpoint of the affected adjacency.

Multi-fault benchmark rows use a `problems` list and nested `inject` maps. The normalized `problem` label is `problem_a+problem_b` for task labels and fingerprints. A task that places the same failure twice keys its `inject` map by `failure[1]` and `failure[2]`; each placement is a separate ground-truth occurrence.

```yaml
- scenario: dc_clos
  topo_size: s
  problems:
    - mtu_mismatch
    - icmp_frag_needed_filter_misconfiguration
  problem: mtu_mismatch+icmp_frag_needed_filter_misconfiguration
  inject:
    mtu_mismatch:
      host_name: leaf_2
      intf_name: eth3
      mtu: "500"
    icmp_frag_needed_filter_misconfiguration:
      host_name: leaf_2
  root_causes:
    - resource:
        kind: interface
        node: leaf_2
        name: eth3
      fault_type: mtu_mismatch
    - resource:
        kind: node
        node: leaf_2
      fault_type: icmp_frag_needed_filter_misconfiguration
```

CLI injection accepts multiple problem IDs and per-fault `--set` overrides as `problem.field=value`.

## Generate ground truth for a failure

Each concrete `ProblemBase` subclass implements `root_cause_resources(params)` next to `inject_fault(params)`. Return catalog resources with the helpers in [`rca/models.py`](../../src/nika/problems/rca/models.py) and [`rca/inventory.py`](../../src/nika/problems/rca/inventory.py).

```python
from nika.problems.rca.inventory import link_containing_endpoint


def root_cause_resources(self, params: MyFaultParams):
    return [link_containing_endpoint(self.net_env, params.host_name, params.intf_name)]
```

For interface-owned faults, use `interface_on` instead. `ProblemBase.get_ground_truth()` combines each returned resource with the class `root_cause_name` (the failure ID / `fault_type`). Failure authors should not maintain a second root-cause table.

The following paths derive labels from the same method:

- `nika failure inject` writes session ground truth.
- Catalog generation (`nika benchmark generate`) writes the candidate catalog.
- `freeze_release` materializes an explicitly supplied flat case file.
- `nika benchmark migrate` upgrades an existing case matrix.

Candidate options and frozen releases store materialized `root_causes` so reviewers can inspect labels. The candidate catalog stores one flat executable case per `failure.cases` entry with the same `root_causes` shape shown above. During injection, NIKA derives the labels again and rejects a case when the derived value differs from the materialized value.

## Submit a diagnosis

During the submission phase, the agent receives a frozen diagnosis report plus a prompt-only catalog: `fault_ontology` entries `{id, description, owner_kind}` and `resources` entries `{id, kind}`. `description` explains what each failure ID means; it must not include injection method or differential diagnosis shortcuts. `submit()` still requires the exact ontology `id` as `fault_type`.

`fault_ontology` always lists every registered fault type except the `healthy` sentinel. The list is the same for `--release`, `--config`, and single-case runs.

1. Read the frozen resource inventory and fault ontology from the submission context.
2. Call `submit()` with the selected pairs.

```json
{
  "is_anomaly": true,
  "root_causes": [
    {
      "resource_id": "link/pc1:eth0--router1:eth0",
      "fault_type": "link_down"
    }
  ]
}
```

The task server rejects an unknown `resource_id` or `fault_type` and does not write `submission.json`. Scoring reads `root_causes` only.

## Score a submission

Exact eval and leaderboard scoring contract. Implementation: [`scoring.py`](../../src/nika/evaluator/scoring.py), [`score_status.py`](../../src/nika/evaluator/score_status.py), [`aggregate.py`](../../src/nika/workflows/leaderboard/aggregate.py).

### Per-trial rule-based metrics

NIKA normally writes `eval_metrics.json` when a counted trial closes with `success` or `agent_failed`. Retryable `endpoint_failed` and `infra_failed` trials close without metrics and can be retried by resuming the run. If metrics are missing for a completed trial with a saved submission, see [Run offline eval](#run-offline-eval).

Detection is binary. Under the current scoring contract, RCA metrics compare distinct predicted pairs with ground-truth occurrences, so repeating the same predicted pair leaves the score unchanged.

The scorer in the engine pinned by `0.2.0` uses distinct fault types for the fault-type metric, resource and fault-type pairs for joint RCA, and resources for localization. It folds equivalent endpoints in joint RCA and localization. Release `0.1.0` originally used exact resource and fault-type sets without endpoint folding. Current CLI reruns and regrades of `0.1.0` use `score_rca_v2`, which accepts more-specific resource matches. See the [versioning policy](../../VERSIONING.md).

The table and matching rules below define the **current scoring contract**:

| Metric group | Predictions (`P`) vs ground truth (`T`) | Fields |
| --- | --- | --- |
| Detection | predicted `is_anomaly` bool vs ground-truth `is_anomaly` bool | `detection_score` (`1.0` or `0.0`) |
| Joint RCA | distinct predicted `(resource_id, fault_type)` pairs vs ground-truth fault occurrences | `rca_precision`, `rca_recall`, `rca_f1` |
| Localization | distinct predicted `resource_id` values vs distinct ground-truth resource groups | `localization_precision`, `localization_recall`, `localization_f1` |
| Fault type | `fault_type` counts from distinct predicted pairs vs ground-truth fault occurrences | `fault_type_precision`, `fault_type_recall`, `fault_type_f1` |

`rca_accuracy` and `localization_accuracy` equal the corresponding recall (backward-compatible aliases).

Let `P` and `T` contain the predicted and ground-truth items for a metric. Let `M` be the maximum number of one-to-one matches between `P` and `T`.

- `precision = M / |P|` (0 if `P` is empty)
- `recall = M / |T|` (0 if `T` is empty)
- `F1 = 2 * precision * recall / (precision + recall)` (0 if both are 0)

The scorer computes F1 from unrounded precision and recall, then rounds all three values to four decimal places.

Fault types match only when they are identical. A predicted resource matches a ground-truth resource when it has the same `resource_id`, or when it is a more specific part of it:

| Ground-truth resource | Also matched by |
| --- | --- |
| `node/{node}` | any `interface/{node}/{ifname}` on that node |
| `link/{tps}` | `interface/{node}/{ifname}` for an endpoint `{node}:{ifname}` of that link |

Joint RCA uses the same rule for the resource half of each pair. Each ground-truth item is matched at most once, so naming both ends of a faulty link scores one true positive and one false positive. A coarser prediction, such as `node/{node}` for an interface fault, does not match.

Failure authors set `root_cause_resource_match = "any"` when a failure's resources are equivalent locations for one occurrence. For example, either endpoint of an OSPF hello interval mismatch can match the same occurrence in joint RCA and localization.

- For a single isolated occurrence, naming both endpoints produces one joint RCA match and one localization match, while both predictions remain in each precision denominator (and both distinct predicted pairs count toward fault-type precision).
- In joint RCA, distinct occurrences of the same fault type can each match a distinct predicted pair (the scorer deduplicates predicted pairs and matches each at most once, so repeating the same pair earns at most one match). In localization, ground-truth groups with the same set of resource IDs are collapsed into one resource group, so two occurrences sharing identical endpoints yield up to two joint RCA matches (when the agent submits two distinct matching pairs) but at most one localization match.
- For `"any"` failures, equivalent locations in `ground_truth.json` represent one occurrence when they share a fault type and `group_id`. Ordinary failures (`root_cause_resource_match = "all"`) group entries by fault type and resource ID. See [`_truth_groups`](../../src/nika/evaluator/scoring.py) for the pairing rule used by older labels without `group_id`.

Fault-type F1 ignores locations during matching and preserves multiplicity. Each distinct predicted pair contributes one count for its fault type, and each ground-truth group contributes one count. For each type, the smaller count is the number of matches. Two occurrences of the same type therefore require two distinct predicted pairs for full fault-type recall.

Special case: when both `P` and `T` are empty, precision, recall, and F1 are all `1.0` only if the submission also says `is_anomaly: false`. That is the correct score for a healthy case. A healthy case submitted as `is_anomaly: true` with an empty `root_causes` list scores `0.0`. An agent that never submits must not reach this path (see `score_status` below).

Unparseable agent `root_causes` score as `0.0` under `scored`. Unparseable `is_anomaly` also scores `0.0`. Trace counters (`in_tokens`, `out_tokens`, `steps`, `tool_calls`, `tool_errors`) are recorded separately. `in_tokens` is uncached prompt tokens plus Anthropic cache creation and cache read. OpenAI-style `prompt_tokens` already include cached tokens, so those are not added again. NIKA normalizes token counts with [`usage.py`](../../src/nika/evaluator/usage.py).

Score columns are only values in `[0, 1]` or `null`. They never store `-1`.

`eval_metrics.json` records `validity_flags`; see [`WARNING_RUN_VALIDITY`](leaderboard-submission.md#warning_run_validity) and [`ERROR_RUN_VALIDITY`](leaderboard-submission.md#error_run_validity).

### Trial `score_status`

Each finished trial stores `score_status` in `run.json`. Benchmark finalization first checks whether the trial has a valid `submission.json`. If `schedule-status.json` is present, it must also record `completed: true` with no error for the saved submission to count.

The scorer returns a status based on the trial files and infrastructure evidence it receives.

- With a submission, successful grading returns `scored`. Missing or corrupt ground truth or a scorer error yields `grading_error`. Restore valid grading inputs and regrade the saved submission. See [Run offline eval](#run-offline-eval).
- Without a submission, the scorer returns `infra_error` if ground truth is missing or unreadable, or if there is evidence of an infrastructure failure. Otherwise, it returns `no_submission`.

When NIKA finalizes a failed benchmark trial, it sets the persisted status from the outcome and failure evidence. For `agent_failed` without a submission that counts, the runner records `infra_error` if the failure itself supplies evidence of an infrastructure failure and `no_submission` otherwise. It writes that status back after scoring, so `run.json` can retain `no_submission` even if the scorer could not read ground truth or received evidence of an infrastructure failure. For retryable `infra_failed` and `endpoint_failed` slots, finalization records `infra_error` and `no_submission`, respectively, and leaves the slots incomplete without scoring them.

| Status | Score columns when returned by the scorer | Primary contribution | Leaderboard packaging & validation (`nika leaderboard submit --dry-run`) |
| --- | --- | --- | --- |
| `scored` | `[0, 1]` | actual value | A completed trial counts toward coverage. |
| `no_submission` | `0.0` | 0 | A completed `agent_failed` trial counts toward coverage. A retryable `endpoint_failed` attempt leaves the slot incomplete. |
| `infra_error` | `null` | 0 | fails validation until retried cleanly |
| `grading_error` | `null` | 0 | fails validation until regraded |

Completing a slot satisfies its coverage requirement. Packing also requires a usable agent trajectory for each included trial and rejects an empty trace with [`ERROR_EMPTY_TRACE`](leaderboard-submission.md#error_empty_trace). Packing can write packages that contain `infra_error` or `grading_error`, which validation rejects. `nika leaderboard submit --dry-run` packs and validates by default. See [Before you start](leaderboard-submission.md#before-you-start) for required trial coverage and [Trial outcomes and retries](benchmark-configuration.md#trial-outcomes-and-retries) for recovery.

Infrastructure evidence includes deployment failures, provider authentication or rate-limit errors, and MCP connection or transport failures. The classifier ignores filesystem paths and requires an error signature beyond a bare mention of a provider, protocol, or tool. Trial status follows the submission-first rule. For how `[TIMEOUT]` command results count as tool errors, see [MCP servers](../agents/mcp-servers.md).

#### Timeout outcomes and scoring

After a worker exit or watchdog timeout, NIKA keeps a counted trial or leaves an incomplete slot for retry. See [Trial outcomes and retries](benchmark-configuration.md#trial-outcomes-and-retries) for recovery and [Timeout outcome precedence](../development/benchmark-contracts.md#timeout-outcome-precedence) for the lifecycle rules.

A timed-out trial with an unfinished schedule can keep a saved answer and numeric metrics while recording `outcome=agent_failed` and `score_status=no_submission` in `run.json`. Aggregation uses the persisted status and gives that trial zero credit.

### Aggregate (leaderboard and `nika eval summary`)

For older results without a recognized `score_status`, NIKA infers the status from the presence of `submission.json` and `ground_truth.json`, the saved metrics, and `agent_error`. See [`resolve_trial_score_status`](../../src/nika/workflows/leaderboard/trial_results.py) for the legacy inference rules.

Each trial contributes its metric score when `score_status=scored`, and `0` for every other status (including `null` scores and missing expected trials). How those trial contributions are aggregated depends on the release contract and command:

- **Published releases `0.1.0` and `0.2.0` (leaderboard packages)**: trial-level mean with fixed denominator `N = case_count × n_trials`: `mean = (sum of per-trial contributions) / N`.
- **Leaderboard packages for releases after `0.2.0`** (see [Leaderboard submission](leaderboard-submission.md#before-you-start) for required split coverage):
  1. **Scope**: headline means (`mean_rca_f1`, `mean_localization_f1`, `mean_detection_score`) aggregate mandatory core, healthy, and multi-fault tasks only. `vendor_deltas` reports optional vendor-twin tasks separately. A matched RCA comparison requires results and an RCA F1 objective for both the twin and its core baseline. The report counts twins without an eligible comparison in `n_unmatched` and sets `delta` to `null` where `n_pairs` is zero.
  2. **Objective eligibility**: a mandatory task qualifies for a metric only when its declared `objectives` include that metric (`detection` for `detection_score`, `localization` for `localization_f1`, `rca` for `rca_f1`; an omitted `objectives` field defaults to all three).
  3. **Two-level averaging**: each qualifying task averages its trial contributions over `n_trials` (missing or non-scored trials contribute `0`), and the headline mean averages those per-task means across all qualifying tasks.
  4. **Empty sets**: if no mandatory task qualifies for a metric, the exported headline `mean_*` is `0.0` while `conditional_mean_*` is `null`.
- **`nika eval summary` aggregate report** (`--report` is enabled by default alongside the per-session CSV; pass `--no-report` for CSV-only output or `--json PATH` to also write the aggregate JSON): pools per-trial contributions directly (`mean = (sum of per-trial contributions) / N`). For an unfiltered report with usable run metadata, `N = max(case_count × n_trials, included_records)`; filtered reports use the selected sessions, and reports without a known expected count use the records present. For releases after `0.2.0`, `nika eval summary` and `nika leaderboard submit --dry-run` can therefore report different headline means even for the same trials.

Always report these as a pair:

- `submission_rate`: `n(scored) / N`. On trial-pooled summaries (`0.1.0`, `0.2.0`, and `nika eval summary`), `N` is the summary's expected-trial denominator above; on leaderboard packages for releases after `0.2.0`, `N` still counts every expected trial included in the package (mandatory trials plus any included optional vendor-twin trials), even though headline means aggregate mandatory tasks only.
- `conditional_mean_*`: over the `scored` subset only (`null` when no scored trials qualify). Trial-pooled summaries (`0.1.0`, `0.2.0`, and `nika eval summary`) pool scored trials directly; leaderboard packages for releases after `0.2.0` average scored trials within each qualifying mandatory task first, then average those per-task means across tasks that have at least one scored trial.

Also report:

- `status_counts` for each `score_status`
- fault-case means for `rca_f1` and `localization_f1`
- healthy-case mean for `detection_score` (RCA/localization are not meaningful for healthy controls)
- `multi_fault_mean_rca_f1`: mean RCA F1 over multi-fault tasks, `null` when the run has none. Leaderboard packages average per-task means; `nika eval summary` averages multi-fault trials.

Example: three trials with primary scores `[1.0, no_submission, no_submission]` yield primary mean `1/3`, `submission_rate=1/3`, and conditional mean `1.0`.

### Run offline eval

Summarize the scores already written by a benchmark run.

```shell
nika eval summary --result_dir results/my_run
```

See [Per-trial rule-based metrics](#per-trial-rule-based-metrics) for when NIKA writes `eval_metrics.json` and when to resume the benchmark to retry incomplete slots.

#### Regrade a saved submission

For a release run, use `nika eval metrics --session_id` to repair one closed trial with a valid submission and `grading_error` or a missing metrics file. This preserves the recorded answer if you need to resume the run.

> [!WARNING]
> Before regrading a scheduled trial, verify `completed: true` with no error in `schedule-status.json`. The offline scorer skips this check even for a single `--session_id`. Regrading a timed-out trial that saved an answer before its schedule completed can change `no_submission` to `scored` and give it credit in aggregates.
>
> Omitting `--session_id` selects all closed sessions under `--result_dir`, including closed error and aborted attempts. Verify that every selected trial is eligible before regrading in bulk. For a repair, use the affected trial's `--session_id`.

For a pinned run, keep the full results directory and find the engine image ID at `provenance.engine.image` in the top-level `run.json`. If that file is absent or has neither `provenance` nor `provenance_history`, look in the top-level `benchmark_job.json`. If the image is missing locally, load the original image with `docker image load -i engine.tar` from a Docker archive, or run `docker pull` using a registry reference that serves the original image. Check the local ID before regrading.

```shell
docker image inspect --format '{{.Id}}' \
  "${RECORDED_ENGINE_ID:?set to provenance.engine.image from the top-level run record}"
```

Continue when this prints the recorded `sha256:` ID. See [Recorded engine for offline scoring](../development/benchmark-contracts.md#recorded-engine-for-offline-scoring) for image and manifest checks. For unpinned runs, `nika eval metrics` uses the installed NIKA scorer for the trial's release.

```shell
nika eval metrics --result_dir results/my_run \
  --session_id "${SESSION_ID:?set to the affected trial's session_id from run.json}"
```

Before resuming the run, check that the regraded trial has `eval_metrics.json` and that `score_status` in its `run.json` is `scored`. If `score_status` is still `grading_error`, correct the grading inputs and regrade again. See [`ERROR_GRADING_ERROR`](leaderboard-submission.md#error_grading_error).

Regrading overwrites `eval_metrics.json` and updates `score_status` in each selected trial's `run.json`.

If the pinned scorer fails with valid inputs, report the defect with the release version, task ID, recorded image ID, and grading error.

See [Aggregate (leaderboard and `nika eval summary`)](#aggregate-leaderboard-and-nika-eval-summary) for denominator rules and [nika eval](../operations/cli-reference.md#nika-eval) for CLI options.

## Materialize labels on a case matrix

`freeze_release` attaches `root_causes` when it writes release YAML from an explicit flat case file. Use `nika benchmark migrate` on an existing YAML matrix whose top level contains `cases`. Do not pass a candidate catalog or release `RELEASE.yaml` manifest.

```shell
uv run nika benchmark migrate \
  --input path/to/cases.yaml \
  --output /tmp/benchmark_labeled.yaml \
  --report /tmp/migration_report.yaml
```

The command rewrites each case from its `scenario`, `problem`, `topo_size`, and `inject` identity fields, then adds `root_causes`. These four fields continue to define the case fingerprint; migration does not copy unrelated per-row fields.

If a failure mapping reports an unresolved root cause, NIKA writes the output and report, marks the row with `root_causes_status: unresolved` and `root_causes_error`, then exits with status 1. Pass `--allow-unresolved` to exit with status 0 while retaining those markers. Benchmark execution recomputes labels for unresolved rows but cannot compare them with a materialized expected value.

Relabel an existing release by migrating its `dev.yaml` or `test.yaml` in place, then rewrite the manifest. Published releases remain immutable.
