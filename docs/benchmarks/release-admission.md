# Release admission

Before freezing a benchmark release, check that each candidate task starts healthy and that any injected failure produces a lasting, observable symptom. Release admission checks stored configurations and runs tasks in real NIKA environments to produce the [admission receipt](../../GLOSSARY.md#benchmarks) required by `nika benchmark freeze`.

Admission applies to candidates and to releases that the installed NIKA runs itself. A release under `benchmark/releases/` whose `RELEASE.yaml` pins a benchmark engine runs its tasks on that engine instead, so the [Release admission workflow](../../.github/workflows/release-admission.yml) skips it with a notice. To verify such a release, run its tasks on the pinned engine as [Verify benchmark engines](../development/testing.md#verify-benchmark-engines) describes.

## Prepare the host

Install [NIKA](../operations/installation.md) with Docker and the [backends and images](../operations/network-scenarios.md#backend-requirements) for the selected environments. Run the checks from the root of a clean checkout. For diagnostic runs only, `--allow-dirty` lets the matrix collect measurements with local changes.

NIKA prepares Batfish on demand. For routing designs that use [NetComplete](../development/scenario-verification.md), build its image from the pinned source.

```shell
source_dir=$(mktemp -d)
git clone https://github.com/nsg-ethz/synet-plus.git "$source_dir"
git -C "$source_dir" checkout 6b7816fdeb1ffa3f41c3954b2102651b120cf4d5
docker build -f scripts/netcomplete/Dockerfile -t nika/netcomplete:experiment "$source_dir"
```

For OpenFlow or P4 forwarding designs, pull the pinned KATch image.

```shell
docker pull "$(uv run python -c 'from nika.validation.netkat.verifier import KATCH_IMAGE; print(KATCH_IMAGE)')"
```

## Run release admission

[Prepare the Dev and Test splits](benchmark-configuration.md#prepare-dev-and-test-splits) as `dev.yaml` and `test.yaml` in `benchmark/candidates/VERSION/`. Commit the split files before running the checks.

When revising a published release rather than adding new failure types, set `revision_of` to that base release version in both `dev.yaml` and `test.yaml`. `nika benchmark freeze` then checks failure coverage against the base release's taxonomy, permits shared network variants across splits, and copies `revision_of` into `RELEASE.yaml`.

1. Replace `VERSION` with the candidate version and run the static checks. They compare stored router configurations with their designs and verify supported network requirements.

   ```shell
   version=VERSION
   candidate="benchmark/candidates/$version"
   out=$(mktemp -d)
   export NIKA_ADMISSION_RESULTS_DIR="$out/live"
   uv run --extra batfish --extra netlab python -m scripts.release_admission.static_gate \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --output "$out/static"
   ```

2. After the static checks succeed, run the live checks on the same commit.

   ```shell
   uv run --extra batfish python -m scripts.release_admission.matrix \
     --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
     --static "$out/static/static.json" --output "$out/admission.json"
   ```

3. If the live checks pass, [freeze the splits](benchmark-configuration.md#prepare-dev-and-test-splits) before the temporary directory is removed.

   ```shell
   uv run nika benchmark freeze --version "$version" --source "$candidate" --admission "$out/admission.json"
   ```

The [Release admission workflow](../../.github/workflows/release-admission.yml) prepares shared images and runs the parallel static checks on `nika-heavy-lab`, fans out `light` tasks across parallel GitHub-hosted `ubuntu-24.04` shards while running heavy classes (`large`, `k8s`, and `clab`) on `nika-heavy-lab`, and then merges the shard receipts and tests the freeze in its own workspace. For a manual `workflow_dispatch` run, supply a tracked candidate directory. For a pull request from the same repository, the workflow looks at each version directory the pull request changes under `benchmark/candidates/` or `benchmark/releases/`. It skips every release that pins an engine, so a pull request that changes only such releases freezes nothing and uploads no artifact. If exactly one other directory changed, the workflow runs the checks on it; if more than one did, the run fails. GitHub checks out the pull request's test merge commit rather than the branch head. Because `nika benchmark freeze` requires the exact clean commit and local container image IDs recorded in `admission.json`, a pull request receipt cannot freeze the unmerged branch head even when the split files match; produce the freeze receipt locally at the target clean commit (steps 1–3 above) or run `workflow_dispatch` on the exact commit you will freeze with those same local images. A `benchmark-<version>` tag checks `benchmark/releases/<version>/` at the tagged commit.

The `release-admission` artifact uploads only `admission.json`, `failure.json` (which records `verdict: "fail"` and SHA-256 hashes of the step logs), and the trial `frozen/` directory; the workflow removes its logs and per-task evidence during cleanup. To diagnose a failed CI run, identify the failed step in GitHub Actions, check out the commit the workflow ran on, and rerun that step locally with the same Dev and Test files: use step 1 for `Verify stored configurations and static contracts` or step 2 for `Run light admission shard` and `Run heavy admission class`. For `Merge shard receipts and freeze candidate` (especially when `candidate` is an existing `benchmark/releases/VERSION` directory, where step 3 stops with `Release destination already exists`), run the workflow's out-of-tree trial freeze against the same source directory and receipt:

```shell
uv run python -c '
from pathlib import Path
from nika.workflows.benchmark.release import freeze_split_release
candidate = Path("'"$candidate"'")
out = Path("'"$out"'")
freeze_split_release(version=candidate.name, source_dir=candidate, admission_path=out / "admission.json", out_dir=out / "frozen")
'
```

Read terminal output for errors raised before a JSON report is written, `$out/static/static.json` for static check results, and the per-task JSON records under `NIKA_ADMISSION_RESULTS_DIR` (or `runtime/release-admission-results/`) for live checks. To narrow a live candidate rerun to one environment or failure, pass both `--cases-file` arguments alongside the filter options from [Check individual tasks](#check-individual-tasks), for example:

```shell
uv run --extra batfish --extra netlab python -m scripts.release_admission.matrix \
  --cases-file "$candidate/dev.yaml" --cases-file "$candidate/test.yaml" \
  --scenario campus_lan --fault dhcp_missing_subnet
```

---

## Check individual tasks

To investigate individual tasks, filter the default benchmark release by environment and failure. The matrix runs static checks when you omit `--static`.

```shell
uv run --extra batfish --extra netlab python -m scripts.release_admission.matrix --scenario campus_lan --fault dhcp_missing_subnet
```

Use `--release` to select a published release. NIKA checks its tasks against the current implementation and leaves published tasks and scores unchanged. A filtered run cannot provide the full candidate receipt.

The default is two workers. Host admission checks available memory and load, and Containerlab environments share a serial slot. Other classes retain their declared concurrency limits. Protocol convergence and persistence checks can make a task take several minutes. Each worker closes the session it created when it finishes or raises an exception.

| Option | Effect |
| --- | --- |
| `--scenario NAME`, `--fault NAME` | Select tasks to check. |
| `--repeats N` | Run each selected task on N fresh deployments. Every repeat must pass. |
| `--force` | Replace the selected tasks' stored measurements. |
| `--retry-failed` | Rerun selected tasks whose current result did not pass. |
| `--allow-dirty` | Collect diagnostic measurements while editing. These results do not count toward admission. |

## Review the evidence

By default, NIKA writes a JSON record for each task to `runtime/release-admission-results/`. The example above sets `NIKA_ADMISSION_RESULTS_DIR` to `"$out/live"` to keep those records with the receipt. Each record contains the task parameters, stage results, observations, Git commit, working-tree state, timestamps, session ID, and container image identities.

For a task with a failure, review the evidence from each stage.

1. The environment and target path are healthy before injection.
2. The Oracle playbook and symptom checks stay negative on the healthy environment, and the default agent tools show no stable anomaly.
3. The standard NIKA injection workflow verifies the fault, aligns saved configurations, and writes the injection record and ground truth.
4. A scan compares agent-readable files and network state before and after injection.
5. The declared symptom appears while an independent control path stays healthy, where the topology provides one.
6. The Oracle solver confirms the fault through the session’s MCP tools and records the result in `oracle.json`. Its playbook must reject declared look-alike failures that the environment supports.
7. The fault artifact and symptom persist through two further observation windows.

Healthy tasks run the environment, agent-view, and Oracle checks without injection. The Oracle runs on the same deployed environment. Its evidence and failed steps remain in the session artifacts. A missing or unsolved Oracle result prevents admission. Only `pass` admits a task. Missing, unsupported, skipped, and failed checks stay distinct. When no independent control path exists, NIKA records that limitation and relies on the baseline, negative control, and repeated symptom checks.

A stored result counts only for the current clean commit, with completed provenance and the required agent-view and Oracle stages. Old or incompatible records require another run. The receipt records the reason for each check that does not apply.

### Injection traces

The leak scan checks files, processes, sockets, links, addresses, routes, firewall rules, queueing state, and supported device tables. It flags new fault-revealing names or content, backup files, and copies of pre-fault state. It masks volatile values in text before comparison and lists ordinary process changes for review.

File times are separate evidence. `file_time_asymmetries` records mtime/ctime changes relative to unchanged peers with the same declared role, platform capabilities, and service type. `file_time_coverage` and `file_time_unreadable_nodes` show where metadata was available. Review time differences manually. Native protocol and management logs can change during normal operation.

The scan does not establish that an agent exploited a trace. Use the [submission audit skill](../../.agents/skills/nika-submission-audit/SKILL.md) to review recorded agent behavior.
