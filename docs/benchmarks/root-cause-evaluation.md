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

Healthy ground truth uses `is_anomaly: false` and an empty `root_causes` list. Benchmark YAML may include `problem: healthy` rows for no-fault control cases; those rows skip injection and persist the same healthy ground truth. A multi-fault case contains one root-cause object for each injected fault source. Each object identifies the resource that the injector mutates. Symptoms and affected peers do not become root-cause labels.

Multi-fault benchmark rows use a `problems` list and nested `inject` maps. The normalized `problem` label is `problem_a+problem_b` for task labels and fingerprints.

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

NIKA writes `eval_metrics.json` when a trial closes (or when you run `nika eval metrics`). Detection is binary. Repeating the same predicted pair does not change a score. Changes to these rules require a new benchmark revision under the [versioning policy](../../VERSIONING.md).

The trial's release selects the scorer, both when the trial closes and when NIKA regrades it. Published releases `0.1.0` and `0.2.0` keep their published scorer, described in [Published release scoring](#published-release-scoring). Every later release and every ad-hoc run uses the current contract in the table below.

| Metric group | Predictions vs ground truth | Fields |
| --- | --- | --- |
| Detection | predicted `is_anomaly` vs ground-truth `is_anomaly` | `detection_score` (`1.0` or `0.0`) |
| Joint RCA | distinct predicted `(resource_id, fault_type)` pairs vs ground-truth fault occurrences | `rca_precision`, `rca_recall`, `rca_f1` |
| Localization | distinct predicted `resource_id` values vs distinct ground-truth resource groups | `localization_precision`, `localization_recall`, `localization_f1` |
| Fault type | fault types of the distinct predicted pairs vs fault types of the ground-truth occurrences, counted with multiplicity | `fault_type_precision`, `fault_type_recall`, `fault_type_f1` |

`rca_accuracy` and `localization_accuracy` equal the corresponding recall (backward-compatible aliases).

For a predicted set `P` and ground-truth set `T`, let `M` be the number of matched pairs in a one-to-one matching between `P` and `T`:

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

A failure declares `root_cause_resource_match = "any"` when its listed resources are equivalent locations for one occurrence. For `bgp_max_prefix_exceeded`, either the receiver or its advertising peer matches the occurrence in joint RCA and localization.

- Naming both endpoints of one occurrence produces one joint RCA match and one localization match. Both predictions stay in the precision denominators.
- Ground-truth entries of an `"any"` failure form one occurrence when they share a fault type and a `group_id`. Entries without `group_id` pair up in emission order, two endpoints per occurrence. Entries of other failures form one occurrence per fault type and resource.
- Two occurrences of the same fault type need two distinct matching predicted pairs for full joint RCA recall. Occurrences with the same set of resources count as one localization group.

Fault-type metrics ignore locations and keep multiplicity. Each distinct predicted pair adds one count for its fault type, and each ground-truth occurrence adds one count. For each type, the smaller count is the number of matches.

#### Published release scoring

Releases `0.1.0` and `0.2.0` score with their published rules, so their scores stay comparable across NIKA versions:

- Joint RCA compares distinct `(resource_id, fault_type)` pairs, and localization compares distinct resources, both with the more-specific resource matching above.
- Fault-type metrics compare the sets of distinct fault types.
- The endpoints of `bgp_max_prefix_exceeded` fold into one resource for joint RCA and localization. No other failure folds its endpoints, including failures that later declared `"any"` matching.

Special case: when both `P` and `T` are empty, precision, recall, and F1 are all `1.0` only if the submission also says `is_anomaly: false`. That is the correct score for a healthy case. A healthy case submitted as `is_anomaly: true` with an empty `root_causes` list scores `0.0`. An agent that never submits must not reach this path (see `score_status` below).

Unparseable agent `root_causes` score as `0.0` under `scored`. Unparseable `is_anomaly` also scores `0.0`. Trace counters (`in_tokens`, `out_tokens`, `steps`, `tool_calls`, `tool_errors`) are recorded separately. `in_tokens` is uncached prompt tokens plus Anthropic cache creation and cache read. OpenAI-style `prompt_tokens` already include cached tokens, so those are not added again. NIKA normalizes token counts with [`usage.py`](../../src/nika/evaluator/usage.py).

Score columns are only values in `[0, 1]` or `null`. They never store `-1`.

`eval_metrics.json` records `validity_flags`; see [`WARNING_RUN_VALIDITY`](leaderboard-submission.md#warning_run_validity) and [`ERROR_RUN_VALIDITY`](leaderboard-submission.md#error_run_validity).

### Trial `score_status`

Each finished trial stores `score_status` on `run.json`. Decision order asks one question first: does `submission.json` exist?

1. **Has submission**
   - Grading succeeds → `scored` (score columns hold the computed `[0, 1]` values).
   - Ground truth missing/corrupt or the scorer raises → `grading_error` (score columns are `null`). Fix GT or scoring code and regrade. Do not re-run the agent.
2. **No submission**
   - Ground truth missing (env/inject never completed) or clear env / LLM API / MCP failure evidence → `infra_error` (score columns are `null`). A trial with `outcome=infra_failed` is still pending, so `--resume` retries it. Resume and `--retry-passes` rerun a completed trial with this status only while another selected trial is pending; see [Rerun trials with `infra_error`](../operations/cli-reference.md#rerun-infra-error-trials). Any residual `infra_error` after retries rejects a leaderboard pack.
   - Otherwise (timeout, max steps, crash, early exit, failed `submit` validation, unknown cause) → `no_submission` (score columns are explicit `0.0`). Do not re-run.

| Status | Score columns | Primary contribution | Follow-up |
| --- | --- | --- | --- |
| `scored` | `[0, 1]` | actual value | — |
| `no_submission` | `0.0` | 0 | do not re-run |
| `infra_error` | `null` | 0 | [rerun](../operations/cli-reference.md#rerun-infra-error-trials); residual rejects pack |
| `grading_error` | `null` | 0 | regrade; presence rejects pack |

Check `outcome` first: a trial with `outcome=infra_failed` or `outcome=endpoint_failed` is still pending, and `--resume` retries it. For completed trials, lifecycle `outcome` stays `success` or `agent_failed` for resume and pack:

- `scored` / `grading_error` with a submission → `success`
- `no_submission` / residual `infra_error` on a completed trial → `agent_failed`

If the agent already wrote `submission.json` and cleanup later hits an infra fault, status stays on the submission path (`scored` or `grading_error`).

Infrastructure evidence includes deployment failures, provider authentication or rate-limit errors, and MCP connection or transport failures. The classifier ignores filesystem paths and requires an error signature, so a bare mention of a provider, protocol, or tool is not evidence.

### Aggregate (leaderboard and `nika eval summary`)

Each trial contributes its score when `score_status=scored`, and `0` for every other status (including `null` scores and trials that never landed). Missing expected trials contribute `0`.

Packages for releases `0.1.0` and `0.2.0` pool trials with a fixed denominator `N = case_count × n_trials`. An unfiltered `nika eval summary` uses the expected count when available. With filters or no expected count, it uses the number of included sessions.

`mean = (sum of per-trial contributions) / N`

Leaderboard packages for later releases average per task instead:

1. Headline means (`mean_rca_f1`, `mean_localization_f1`, `mean_detection_score`) cover the mandatory core and healthy tasks. `main_score` equals `mean_rca_f1`.
2. A task counts toward a metric only when its `objectives` include that metric (`detection`, `localization`, or `rca`). A task without `objectives` counts toward all three.
3. Each task averages its trial contributions over the release's `n_trials`, and the headline mean averages those task means.
4. Optional [vendor-twin](../../GLOSSARY.md#benchmarks) tasks stay out of the headline means. `vendor_deltas` reports, per vendor tier and router platform, the mean RCA F1 difference between each twin and its core task, with a 95% confidence interval clustered by fault type. Twins whose core task or own trials are missing count in `n_unmatched`.
5. `healthy_false_positive_rate` is the mean share of scored healthy trials that reported an anomaly, averaged over healthy tasks.

Always report these as a pair:

- `submission_rate = n(scored) / N`, where `N` counts every expected trial in the package
- `conditional_mean_*` over the `scored` subset only (`null` when no scored trial qualifies). Per-task packages average the scored trials within each task first.

Also report:

- `status_counts` for each `score_status`
- fault-case means for `rca_f1` and `localization_f1`
- healthy-case mean for `detection_score` (RCA/localization are not meaningful for healthy controls)
- `case_consistency`, the share of tasks in which every trial scored `rca_f1 = 1`

Leaderboard pack/validate rejects a package when any trial has `grading_error` or residual `infra_error`.

Example: three trials with primary scores `[1.0, no_submission, no_submission]` yield primary mean `1/3`, `submission_rate=1/3`, and conditional mean `1.0`.

### Run offline eval

Benchmark runs write metrics when each trial closes. Regrading a saved submission with `nika eval metrics` overwrites its `eval_metrics.json`. For a run with a recorded engine image, NIKA uses that image and stops if the image is unavailable. With no engine pin, the installed NIKA applies the published scoring rules for releases `0.1.0` and `0.2.0` and its current rules for later releases and ad-hoc runs.

```shell
nika eval metrics --result_dir results/my_run
nika eval summary --result_dir results/my_run
```

`nika eval metrics` with `--result_dir` and no `--session_id` processes every closed session under that directory. The summary pools trial scores, as leaderboard packages do for releases `0.1.0` and `0.2.0`. Later packages average eligible tasks and report vendor comparisons separately. See the [aggregation rules](#aggregate-leaderboard-and-nika-eval-summary) and [CLI options](../operations/cli-reference.md#nika-eval).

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
