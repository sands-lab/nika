# Versioning policy

NIKA uses one version number for the benchmark task dataset and the orchestrator, so results stay comparable while the software keeps evolving. Here, *task dataset* means the benchmark's task definitions and their evaluation data, not the agent trajectories collected from runs.

The version has the form **`EDITION.REVISION.PATCH`**. The first two components identify the benchmark revision used for evaluation; the third identifies software updates within that revision.

| Component | Meaning | Increment it for | Example |
| --- | --- | --- | --- |
| **Edition** | A new benchmark edition | A substantial expansion of the task set, or a significant redesign of the benchmark or its evaluation protocol. | `1.x.y` → `2.0.0` |
| **Revision** | A correction to the current edition | Corrections to existing tasks, ground truth, scoring, or execution behavior, such as failure injection, that has repoertedly affectect evaluation and required one or more fixes. | `1.0.x` → `1.1.0` |
| **Patch** | An orchestrator update that preserves the benchmark | Software fixes or improvements that do not materially change the tasks, evaluation conditions, or scoring. | `1.0.0` → `1.0.1` |

When a component increases, the components to its right reset to zero.

Classify a change by its effect, not by where it is implemented. A change made entirely in the orchestrator still needs a new revision if it changes what the agent encounters or how its answer is evaluated.

## Releases and reproducibility

Published releases do not change. New releases use the Git tag `v<version>`, and a correction produces a new version. Legacy releases `0.1.0` and `0.2.0` predate release tags. Each uses as its reference the commit on its `release/<version>` branch that it pins as its benchmark engine: `489acb5e74e4607f5c1bde180dd3431485a17509` for `0.1.0` and `5abbbbc3d90f4f0a11f27e5c75cefe96338c0745` for `0.2.0`. As a one-time exception, both moved in place, from their first engines `af0c63f2bfba` and `543fcae713ea`, to engines that the current frontend can drive, with the same tasks and scoring, instead of publishing patch releases. Leaderboard validation treats a 0.2.0 run recorded at `543fcae713ea`, or at a commit that pins it, as a run of the current reference, because both commits hold the same release files. Leaderboard CI validates against the same references, which are declared in `src/nika/workflows/benchmark/official_release.py`. Validation reads those frozen definitions independently of the latest auditor checkout. Existing historical submissions with different definitions remain identifiable as release drift; their scores are not rewritten.

Patches can be frequent. Group benchmark corrections into infrequent revisions where practical, and publish new editions as deliberate releases.

| Where | Shows | Example |
| --- | --- | --- |
| Leaderboard and UI | Benchmark revision | `1.0` |
| GitHub releases | Full version | `1.0.3` |
| Run provenance | Benchmark revision, full version, and Git commit | `1.0`, `1.0.3`, commit SHA |

Results from different benchmark revisions must stay distinguishable, because a correction can change scores even when the task set is unchanged.
