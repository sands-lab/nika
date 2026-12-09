# Benchmark audit

This page is for maintainers preparing a benchmark release. Run release admission to verify Dev and Test candidate tasks and produce the [admission receipt](../../GLOSSARY.md#benchmarks) (`admission.json`, the JSON record of static and live verdicts across both splits) required by `nika benchmark freeze`. The static gate checks stored configurations and modeled network requirements. The live gate deploys each task and checks whether its fault is observable and diagnosable through the agent's tools. It also checks that the diagnosis distinguishes the fault from declared alternatives supported on the same deployment, and records when that check does not apply.

## Run release admission

For the local audit that will produce the release, merge the candidate pull request first and use a clean checkout that contains the merged candidate. Run the commands from the repository root. Use the standard [NIKA installation](../operations/installation.md) and the backends and images required by the candidate splits. For Kubernetes environments, NIKA prepares missing workload caches during startup and loads the images into k3s. A cold cache requires access to the image registries. See [Backend requirements](../operations/network-scenarios.md#backend-requirements) and [Kubernetes scenarios](../operations/network-scenarios.md#kubernetes-scenarios).

The candidate splits in the example include IOS XR and RouterOS tasks. Install both licensed images before running the live audit. See [Prepare vendor images](../operations/installation.md#prepare-vendor-images).

NIKA builds the Batfish verifier image when it is missing. Pull the pinned KATch image before running the static gate. Release admission supports unscheduled single-fault and healthy tasks. Specify both candidate splits so the receipt covers the entire release.

1. Set the target version and output directory, pull the KATch verifier image, and run the static gate:

   ```shell
   version=0.3.0
   candidate="benchmark/candidates/$version"
   audit="runtime/release-admission-$(date +%Y%m%d-%H%M%S)"
   export NIKA_AUDIT_RESULTS_DIR="$audit/live"

   docker pull "$(uv run python -c 'from nika.validation.netkat.verifier import KATCH_IMAGE; print(KATCH_IMAGE)')" && \
   uv run --extra batfish --extra netlab python -m scripts.benchmark_audit.static_gate \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --output "$audit/static"
   ```

2. Wait for the static gate command to exit `0` before running the live matrix. A failed gate can still write `static.json`. Fix any reported failures and rerun the gate before using its output. For multi-host runs, use [Run across audit hosts](#run-across-audit-hosts) instead of the command below.

   ```shell
   uv run --extra batfish python -m scripts.benchmark_audit.matrix \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --static "$audit/static/static.json" --output "$audit/admission.json"
   ```

The static gate checks that stored router configuration digests match the current designs. It uses Batfish for supported routing models and KATch for supported forwarding models to check healthy requirements and declared fault effects. The static result records where each verifier applies and gives reasons for exclusions. [Static gate implementation](../../scripts/benchmark_audit/static_gate.py)

The live matrix records per-task evidence under `NIKA_AUDIT_RESULTS_DIR` and closes each session it creates. Only run the freeze step below after both the static gate and the full live matrix succeed (running freeze after a failed matrix run could pick up an older receipt left at `--output`).

### Create a local release directory

```shell
uv run nika benchmark freeze --version "$version" --source "$candidate" --admission "$audit/admission.json"
```

`nika benchmark freeze` validates `admission.json` for coverage of every task, passing stages, the current clean commit, and the installed container image IDs, then writes a local release directory under `benchmark/releases/<version>/`. The receipt carries per-task verdicts, stage statuses and reasons, and evidence digests. Local runs of this unpinned release use the installed engine.

Commit the generated release directory, including `RELEASE.yaml` and both split files. Preserve that commit on the published maintenance branch `release/<version>` so it remains available after a squash merge. In a follow-up commit, add the complete `engine` block to `RELEASE.yaml`, including `engine.api.version` as shown in the [release manifest example](../development/benchmark-contracts.md#a-release-manifest). Set `engine.tag` to the SHA on the maintenance branch that contains the generated inventory. The engine image is built from a Git archive of that commit.

In the same follow-up commit, record the digest of `dev.yaml` as `splits.dev.sha256` and the digest of `test.yaml` as `splits.test.sha256` in `RELEASE.yaml`. Compute them from the frozen files.

```shell
sha256sum "benchmark/releases/${version:?set to the release version}/dev.yaml" \
  "benchmark/releases/$version/test.yaml"
```

### Check release admission in CI

Open the generated release pull request from a branch in the main repository based on a commit that already contains the merged candidate. The admission job requires the pull request diff to change exactly one version directory across `benchmark/candidates/` and `benchmark/releases/`. It runs both gates on the checked-out commit, produces a fresh receipt, and verifies it by freezing the split in its audit workspace. A `benchmark-<version>` tag also triggers the admission workflow for the matching release directory. [Release admission workflow](../../.github/workflows/release-admission.yml).

### Publish the release

Wait for the generated release's pull request to pass the Release admission check before publishing. From the checkout containing the final manifest, verify both splits against the pinned engine before tagging. The check uses the local Docker daemon to start the engine container, verify release identity and split file digests, and check the task list for each split.

```shell
uv run python - "${version:?set to the release version}" <<'PY'
import sys

from nika.workflows.benchmark.release import load_release, pinned_release_tasks

for split in ("dev", "test"):
    release = load_release(sys.argv[1], split=split, read_tasks=False)
    if not release.manifest.get("engine"):
        raise SystemExit("RELEASE.yaml is missing the engine pin")
    if not release.manifest["splits"][split].get("sha256"):
        raise SystemExit(f"RELEASE.yaml is missing splits.{split}.sha256")
    tasks = pinned_release_tasks(release)
    print(f"{release.ref} {split}: verified {len(tasks.tasks)} tasks")
PY
```

Once both splits pass and the release pull request merges, tag the commit on the target branch that contains the final manifest. For a squash merge, tag the resulting squash commit. Push `v<version>` to the canonical `sands-lab/nika` repository so leaderboard validation can resolve the official release. The admission workflow uses the separate `benchmark-<version>` tag trigger described above. See the [versioning policy](../../VERSIONING.md).

---

Reference options, multi-host sharding, and historical release audit records.

### Matrix options

For runs filtered by `--resource-class`, `--scenario`, or `--fault` and for runs with uncommitted changes, set a separate `NIKA_AUDIT_RESULTS_DIR`, such as `runtime/release-admission-debug/live`. If you pass `--output`, point it to a separate receipt path too. A filtered run can overwrite the full receipt required by `nika benchmark freeze`. A dirty checkout makes cached evidence stale, so the audit can overwrite passing records before it refuses to write a receipt.

| Option | Effect |
| --- | --- |
| `--jobs` | Number of tasks to run in parallel on this host. |
| `--resource-class` | Run only tasks of one resource class: `light`, `large`, `k8s`, or `clab`. |
| `--repeats` | Number of repetitions per task that must pass. The matrix reuses current cached evidence unless you pass `--force` (reruns every selected repetition) or `--retry-failed` (reruns failed evidence). |
| `--retry-failed` | Schedule fresh deployments for tasks whose stored repetition did not pass, and also rerun any neighboring task needed to re-verify a failed confusable-fault check. If a failure came from static evidence in `static.json`, rerun the static gate first. |
| `--force` | Rerun all selected live tasks and refresh cached evidence. Use `--force` across the full matrix whenever candidate container images change on the same commit so `admission.json` records the installed image IDs required by `nika benchmark freeze`. |
| `--scenario`, `--fault` | Filter to specific tasks for debugging. |
| `--allow-dirty` | Permit diagnostic runs with uncommitted changes. The final check exits nonzero and refuses to write a receipt if the checkout or static evidence is dirty. On a clean checkout with matching clean static evidence, the audit can reuse current live evidence and write a receipt. |

### Run across audit hosts

Split the live matrix across multiple worker hosts to shorten admission time while keeping tasks that check confusable faults for one another on the same shard. Run step 1 of [Run release admission](#run-release-admission) and confirm the gate exits `0` before distributing `static.json` to the workers. Use the same clean commit and candidate splits on the worker and merge hosts. Each worker needs the environment images for its shard. When shards share an image reference, their receipts must record the same image ID.

1. For example, across four worker hosts (`shards=4`), create a fresh shard directory on each host (setting `shard=0` through `shard=$((shards - 1))`):

   ```shell
   version=0.3.0
   shards=4
   shard=0
   candidate="benchmark/candidates/$version"
   audit="runtime/release-admission-shard-$shard-$(date -u +%Y%m%dT%H%M%SZ)"
   export NIKA_AUDIT_RESULTS_DIR="$audit/live"
   mkdir -p "$audit/static"
   ```

2. Copy `static.json` from the static-gate host into `"$audit/static/static.json"`.
3. Run the shard:

   ```shell
   uv run --extra batfish python -m scripts.benchmark_audit.matrix \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --static "$audit/static/static.json" \
     --shard-index "$shard" --shard-count "$shards" \
     --output "$audit/admission-$shard.json"
   ```

Only after every worker's matrix command exits `0`, merge the newly written shard receipts on a host with the same clean checkout. The merge checks the image IDs in the receipts directly, so the merge host can run without the environment images.

1. Create a fresh merge directory (setting `shards` to the same `--shard-count` used on the workers, `4` in this example):

   ```shell
   version=0.3.0
   shards=4
   candidate="benchmark/candidates/$version"
   audit="runtime/release-admission-merged-$(date -u +%Y%m%dT%H%M%SZ)"
   mkdir -p "$audit"
   ```

2. Copy every shard receipt (`admission-0.json` through `admission-$((shards - 1)).json`) into `"$audit/"`.
3. Merge the receipts:

   ```shell
   uv run python -m scripts.benchmark_audit.matrix merge \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --output "$audit/admission.json" "$audit"/admission-*.json
   ```

After the merge command exits `0`, pass the new `"$audit/admission.json"` to `nika benchmark freeze` on a host with the same clean checkout and all required environment images installed at the recorded IDs. See [Create a local release directory](#create-a-local-release-directory).

## Live admission checks

| Stage | Required observation |
| --- | --- |
| Healthy baseline | The environment and target path are healthy. Declared background traffic is running. The symptom and the fault's reference diagnosis both stay negative before injection. |
| Injection and leak scan | The standard NIKA workflow verifies the injected artifact and records ground truth. Agent-readable files and network state expose no injection traces that reveal the answer. |
| Fault effect and diagnosis | The symptom is observed after injection, including on tasks where the deployed-effect check is inapplicable. Declared deployed-effect checks pass where supported, and an independent control path stays healthy where available. The Oracle confirms the fault through the session's MCP tools. |
| Confusable faults | For each compatible confusable fault B, run the reference diagnosis for fault A on a task where B is injected. The observations must complete, and the diagnosis must not confirm A. |
| Persistence | The fault artifact and symptom are present at both follow-up checks. |

Healthy tasks verify the baseline, agent-visible state, Oracle result, and final environment health. The receipt records reasons for stages outside the supported static or deployed model, and for tasks with no independent control path or compatible confusable fault. A failed check or missing required evidence blocks admission.

Multi-fault tasks must match a task in the [combination catalog](../operations/failures.md#failure-combinations). The audit injects each failure alone and checks its artifact and symptom, then runs the task's authored schedule and checks the catalog's joint outage or masking relation and the effect of each repair. It runs every planned playbook on the healthy environment and requires the Oracle to confirm every active failure. Each placement gets its own confusable-fault check, which excludes the task's active failures. Schedule offsets and placements are part of the task's audit identity. Recovery and a final environment check complete the audit.

### Injection traces

The leak scan compares agent-readable files, process and socket state, network state, and supported device tables. It checks for fault-revealing names, content, backups, and copied pre-fault state. The report also records file-time asymmetries relative to comparable peers for review. Use the [submission audit skill](../../.agents/skills/nika-submission-audit/SKILL.md) to review how an agent used those observations.

## Historical audit for release 0.2.0

The audit found faults that left distinctive artifacts, healthy environments that looked faulty, and incorrect ground-truth labels. The fixes include the following changes.

- Kubernetes environments clear startup warnings before diagnosis, and the enterprise WAN uses `fq_codel` to reduce queueing under healthy traffic. [Kubernetes bootstrap warnings](../../src/nika/audit/kb_data/issues/LURE-K8S-BOOTSTRAP-WARNINGS.yaml), [Enterprise WAN bufferbloat](../../src/nika/audit/kb_data/issues/LURE-ENTERPRISE-BUFFERBLOAT.yaml).
- Failure injection derives addresses and rule priorities from the environment so placeholder values do not give away the fault. [Non-native injected values](../../src/nika/audit/kb_data/issues/LEAK-NON-NATIVE-VALUES.yaml).
- CoreDNS isolation now labels the node that holds the isolation rules as the failed resource. [Ground-truth resource corrections](../../src/nika/audit/kb_data/issues/LABEL-GT-WRONG-RESOURCE.yaml), [0.2.0 task corrections](../../benchmark/releases/0.2.0/README.md#case-corrections).
