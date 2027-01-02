---
scope:
  - src/nika/release/**
  - benchmark/releases/**
  - src/nika/net_env/utils/kathara/docker_files/docker_images.py
tests:
  - tests/leaderboard/test_official_release.py
  - tests/benchmark/test_release.py
  - tests/benchmark/test_release_isolation.py
  - tests/benchmark/test_trials.py
  - tests/nika/net_env/test_docker_images.py
status: implemented
---

# A. Release manifest

Part of the [benchmark release contracts](../benchmark-contracts.md). The [versioning policy](../../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

[`RELEASE.yaml`](../../benchmark/releases/0.3.0/RELEASE.yaml) declares release identity, split files and hashes, trial defaults, required images, and scoring policy. Its `engine` block selects the engine implementation and lifecycle API:

```yaml
engine:
  tag: e0d61cc7be62
  api:
    version: 1
```

Despite the field name, `engine.tag` accepts a Git tag or commit (for example `489acb5e74e4` in release `0.1.0`, `e0d61cc7be62` in release `0.2.0`, and the pinned `release/0.3.0` commit in release `0.3.0`). The frontend builds that reference from a clean `git archive` (fetching a missing commit or `release/<version>` branch from `origin` automatically when reachable), so uncommitted changes cannot enter the image. `nika engine build <ref>` builds it ahead of time; otherwise the first release run builds it when no local image carries a matching commit label. Start maintenance from the pinned commit, keep pinned commits reachable, and never move a published tag. A fix that leaves the tasks, fault injection and scoring of a release unchanged may move its pin to a new commit on `release/<version>`. Push that commit first, put it first in [`PUBLISHED_COMMITS`](../../src/nika/release/official.py), and keep the earlier pins there so that their runs still validate.

When reading the exact published commit from the official repository, supply the registered tag before validating the temporary manifest (since the commit cannot name itself), retain its API version, and verify declared task hashes. Other manifests must supply their own valid engine reference whenever they declare an engine.

<a id="A-MANIFEST-1"></a>
**A-MANIFEST-1.** The [official release reader](../../src/nika/release/official.py) checks the requested version and all declared split hashes before sharing a downloaded release across callers. A failed read leaves the same repository, commit, and version available for retry. Concurrent readers retain usable paths for the process lifetime. Checked by: `tests/leaderboard/test_official_release.py`.

A manifest may also specify `engine.image`. The frontend uses that image when available locally or pullable, and otherwise builds from `engine.tag`. An image override does not check the image's commit label against the Git reference; run provenance records the image ID actually used.

The pinned engine checks, builds, and pulls its own lab images at deployment using its own Dockerfiles. The frontend checks vendor licenses and prepares the agent sandbox without touching the release's lab image tags during preflight. Because different engine commits can build different images under the same lab tag, run overlapping labs on separate Docker daemons.

<a id="A-IMAGE-1"></a>
**A-IMAGE-1.** Workers sharing a Docker daemon serialize each [local image build](../../src/nika/net_env/utils/kathara/docker_files/docker_images.py): resolve parents first, serialize missing or stale builds by image tag across both shared-state engine containers and independent state directories of the same host user under an owner-checked host lock directory, recheck the build hash after acquiring locks, release locks on failure, and still honor explicit force rebuilds. Checked by: `tests/nika/net_env/test_docker_images.py`.

<a id="A-MANIFEST-2"></a>
**A-MANIFEST-2.** A named release selector must contain one version component matching the manifest. Explicit absolute directories and `load_release_from_dir` use the manifest version. For an in-process run selected by directory, preflight and spawned workers must read tasks from that directory. When the run records that release with a null engine image, offline grading must continue to use the in-process scorer even if a bundled version has the same name. Audits select the trusted local manifest independently of the directory and grade with its engine. Checked by: `tests/benchmark/test_trials.py`, `tests/benchmark/test_release.py`.

For external in-process releases that aggregate by task, save the verified `TaskList` as `local_task_list` in the run record. The [offline report](../../src/nika/workflows/eval/report.py) must use the saved task order and repeats after the source directory is removed. Reject a different version, split, digest, task count or duplicate IDs. For older records, check any recorded split hash before using a same-named local release. The saved task list grants no authority to select an audit engine.

Validate release identity, scoring fields, trial defaults, and split metadata before loading tasks. Every split file must be a direct child of the release directory (no symlinks or path traversal). If a pinned release omits its count, count rows using its historical format without applying the current task schema. Atomic staging and release-freeze rules live in [Benchmark construction](../benchmark-construction.md#from-a-candidate-to-a-release).

<a id="A-MANIFEST-3"></a>
**A-MANIFEST-3.** A newly frozen manifest declares `schema_version` at top level. The frontend checks it before reading tasks or selecting an engine. Manifests without it leave the format to the frontend. Before deploying trials, the frontend checks the supported engine API version and compares the manifest's task-file hashes with those reported by `describe` and `list_tasks`. A pinned engine supplies the tasks. If the selected local split differs from the official copy or cannot be read, the frontend warns about drift and marks any resulting run unofficial. The engine must still pass both hash checks. See [`catalog.py`](../../src/nika/release/catalog.py). Checked by: `tests/benchmark/test_release_isolation.py`.

Optional `evaluation` fields constrain release runs:

| Field | Meaning | When omitted |
| --- | --- | --- |
| `access` | Diagnosis tool and node access policy | All tools and nodes allowed |
| `max_trial_sec` | Maximum permitted agent timeout | No release-specific bound |
| `submission_modes` | Allowed structured or unstructured submission modes | Both modes allowed |
| `validity.max_harness_rate` | Highest rate of each harness validity flag (`truncated_final_turn`, `infra_error`) accepted by `nika leaderboard validate` | 5% |

The frontend rejects a configured access role with a different policy, an explicit zero or above-limit timeout when `max_trial_sec` is set (`0 < timeout <= max_trial_sec`), a disallowed submission mode, or a pinned engine that lacks a requested capability (such as native Oracle on `0.1.0` or per-phase tool-call caps on `0.2.0`). Leaderboard validation reads `max_harness_rate` from the release manifest with no CLI override. The submitter chooses step, token, and time budgets within these constraints; the engine fixes tool output limits in code. Published releases do not change; corrections require a new version under [VERSIONING.md](../../VERSIONING.md).
