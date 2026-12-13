# Leaderboard submission internals

Use this reference to maintain release checks, result packaging, and validation reports for `nika leaderboard`. For submission commands and metadata, see [Leaderboard submission](../benchmarks/leaderboard-submission.md).

## Module map

The packaging and validation modules live in [`src/nika/workflows/leaderboard/`](../../src/nika/workflows/leaderboard/).

| Module | Responsibility |
| --- | --- |
| `submit.py` | Orchestrates pack → validate → account checks → GitHub PR → Hugging Face PR. Stops before any remote step on pack, validation, or authentication failure. |
| `pack.py` | Builds the scores package and the sibling trajectories package from a finished release-run directory. |
| `validate.py` | Local validation of a scores package (identity, coverage, aggregates, score status, run validity, secrets). Same checks as leaderboard CI. |
| `validate_trajectories.py` | Validates the trajectories package: required files, forbidden files, JSONL parsing, trial-set pairing. |
| `release_check.py` | Compares package or result-dir trial IDs against the official release; detects release drift. |
| `issues.py` | Stable finding codes (`ERROR_*`, `WARNING_*`) with cause and fix text. Severity is derived from the prefix. |
| `trial_results.py` | Builds `TrialResult` records from session directories. Shared by leaderboard packing and offline eval reporting so both derive outcome, fault types, and metrics identically. |
| `aggregate.py` | Aggregates per-trial metrics into `metrics.json` and `rca_confusion.json`. |
| `contact.py` | Encrypts the contact email into `contact.age` and checks that a package's copy is addressed to the maintainer key. |
| `meta_input.py` | `metadata.yaml` / `README.md` templates, loaders, slug derivation (`submission_slug`, `slugify_name`, public harness map). |
| `hf_model.py` | Resolves and pins the open-weight Hugging Face repo and revision into `agent.extra`. |
| `schema.py` | Package schemas, `ScoreStatus`, `TRAJECTORY_REQUIRED_FILES`, `TRAJECTORY_OPTIONAL_SUCCESS_FILE`, `TRAJECTORY_FORBIDDEN_NAME_FRAGMENTS`. |
| `secrets.py` | Scans package text for credentials and absolute host paths. |
| `github_cli.py`, `hf_cli.py` | Thin `gh`/`git` and Hugging Face Hub wrappers (fork handling, PR creation). |
| `remote.py`, `hf_remote.py` | Default repo constants (`sands-lab/nika-leaderboard`, `nika-bench/nika-trajectories`) and remote path helpers. |

Run-validity flags live in [`src/nika/evaluator/validity.py`](../../src/nika/evaluator/validity.py); score status in [`src/nika/evaluator/score_status.py`](../../src/nika/evaluator/score_status.py).

## Invariants that couple code and docs

- `issues.py` links each finding to the user guide section whose anchor is the lower-cased code (`#error_release_drift`). Every `ERROR_*`/`WARNING_*` code in `issues.py` must keep a `### \`CODE\`` heading in `docs/benchmarks/leaderboard-submission.md`, with no emoji or extra words in that heading. Adding a code means adding a section; renaming one means updating both.
- The user guide's `## Validation errors` heading is linked from `docs/operations/cli-reference.md` (`#validation-errors`); keep it plain.
- Packing and offline eval must stay numerically identical; change outcome or metric derivation only in `trial_results.py`.

## Submit flow

1. Resolve metadata: `--submission <dir>` (edited `metadata.yaml` + `README.md` from `nika leaderboard template`) or `--name` + `--authors` + `--email`, which generate both from the run's recorded model and agent framework.
2. Resolve the model record (`hf_model.py`, below). Stops before packing if an open-weight model cannot be identified.
3. Pack scores into `{result_dir}/{YYYYMMDD}_{slug}/` (or `--out`) and trajectories into the sibling `{YYYYMMDD}_{slug}_trajectories/`. Packing first checks each trial's `trace_seal` in `run.json`: when a trial ends (but not on Ctrl+C), the benchmark runner records the byte length and sha256 of `messages.jsonl` and `nika.jsonl`. `messages.jsonl` must match exactly; `nika.jsonl` may grow, because regrading appends events. A changed file, or a missing seal in a run where other trials are sealed, raises `ERROR_TRACE_EDITED`. Runs recorded before sealing are not checked, and the packaged copies cannot be rechecked because packing redacts them.
4. Validate both unless `--skip-validate` (local only; GitHub CI still validates scores).
5. Check `gh` and Hugging Face authentication. `--dry-run` stops here and needs no authentication.
6. Open the GitHub PR under `submissions/<release_version>/{YYYYMMDD}_{slug}/` with the `leaderboard-submit` label (the leaderboard repo requires it on submission PRs). Without push access, `github_cli.ensure_fork` creates or reuses a fork. Over HTTPS, git uses the `gh` credentials; over SSH, a working GitHub SSH key is required. With no git author configured, the commit uses the GitHub login.
7. Open the Hugging Face dataset PR (a Hub Discussion/PR) under `trajectories/<release_version>/{YYYYMMDD}_{slug}/` (same slug, no `_trajectories` suffix).
8. Print both PR URLs. The command never merges.

Partial failure: if the Hub upload fails after the GitHub PR opens (network, Hub permissions), the error prints the GitHub PR URL and a retry command with `--skip-github --out <original-scores-package-directory>`, so trajectories upload under the original package name even on a later date.

Flags: `--dry-run`, `--hf-model`, `--hf-revision`, `--proprietary`, `--draft`, `--skip-github`, `--skip-trajectories`, `--skip-validate`, `--out`, `--title`, `--body`, `--repo`, `--traj-repo`, `--release-source official|local`.

### Package naming

Directory name `YYYYMMDD_<framework>_<model>`, lowercase ASCII words joined by underscores (validated on `--out`). The framework is the public harness name, not the NIKA agent ID: `cli.claude` → `Claude Code` → `claude_code`; `cli.codex` → `Codex`; `cli.opencode` → `OpenCode`; `cli.dsh` → `DeepSeek Harness`; `byo.langgraph` → `ReAct` → `react`. The map is in `meta_input.py`. Example: `20261012_claude_code_gemma_4_31b_it`.

## Release identity and drift

Validation computes expected trials from the official `benchmark/releases/<version>/` files in `sands-lab/nika`. New releases use `v<version>` tags; historical releases use the published reference listed in the [versioning policy](../../VERSIONING.md#releases-and-reproducibility). Each trial ID includes a hash of its task definition.

- `nika benchmark run --release` compares the checkout's release files with the official reference and lists changed tasks, asking whether to continue before any trial runs.
- `submit` and `nika leaderboard validate` read the official files by default, using the same release reference as leaderboard CI. `--release-source local` checks against the checkout for offline development and adds `WARNING_LOCAL_RELEASE`; it does not establish conformance to the official release.
- `release_check.py` reports `ERROR_RELEASE_DRIFT` once per task when all of a task's expected trials are missing but trials with the same task stem and a different hash are present, or when the release files at the run's recorded `nika_git_commit` define a task differently (for example, different ground truth). The error lists changed tasks and the official commit. Follow the user guide's [release-drift recovery](../benchmarks/leaderboard-submission.md#error_release_drift) to preserve the original results and settings.
- If the recorded commit is in neither the local repo nor GitHub, only trial IDs are compared and the report carries `WARNING_RUN_COMMIT_UNVERIFIED`.

Release settings that differ at the recorded producer commit produce `ERROR_BENCHMARK_MISMATCH`, even when all task identifiers match. Scores and independent trajectory validation both check the producer's release settings.

Each submission validates against its own patch release's official reference. For a patch release (`EDITION.REVISION.PATCH` with `PATCH > 0`, such as `0.2.1`), `release_check.py` also compares the patch release against its revision's base release (`0.2.0`) through `patch_comparability_drift`: engine commit differences across patches are ignored, while any difference in the submitted split's task file, ground truth, split names, or scoring/evaluation settings raises `ERROR_BENCHMARK_MISMATCH` (release-level verification via `verify_revision_patches_comparable` checks every split). `pack.py` writes `benchmark.revision` alongside `benchmark.version` in `results/identity.yaml` so leaderboard consumers can group comparable patches by benchmark revision while keeping full release versions in storage paths and entry details; older packages that omit `benchmark.revision` remain valid.

## Coverage and scoring

- Coverage is exact: `case_count × n_trials` finished slots, with both values from the release. Example for 0.2.0: test 85 × 3 = 255, dev 84 × 3 = 252. Runs limited by `--task-id` or a single trial fail unless the directory already holds every required trial.
- Agents submit `(resource_id, fault_type)` pairs; scoring uses set metrics on those pairs. Primary means use the fixed denominator `N = case_count × n_trials`; non-`scored` trials contribute 0. Full rules: [root-cause evaluation](../benchmarks/root-cause-evaluation.md#score-a-submission).
- `score_status` (in each trial's `run.json`): `scored`, `no_submission` (agent fault, counts as 0, do not rerun), `infra_error` (no submission and missing ground truth or env/LLM API/MCP failure evidence; a completed trial is rerun by resume and `--retry-passes` only while another selected trial is pending; see [Rerun trials with `infra_error`](../operations/cli-reference.md#rerun-infra-error-trials)), `grading_error` (submission exists but ground truth or scorer failed; regrade, do not rerun the agent). Any `grading_error` or residual `infra_error` rejects the package with no threshold (`ERROR_GRADING_ERROR`, `ERROR_INFRA_ERROR`).

## Run-validity flags

`nika.evaluator.validity` derives per-trial flags from `messages.jsonl`, `submission.json`, `nika.jsonl`, and `run.json`, and recomputes them for older runs. `nika eval summary` prints per-flag counts and rates (`validity_counts`, `validity_rates` in JSON). Packing stores `validity_flags` in each trial `result.json` and `validity_counts` in `metrics.json`; `eval_metrics.json` also records them.

| Flag | Meaning | Finding |
| --- | --- | --- |
| `no_submission` | No readable `submission.json` with a `root_causes` list | `WARNING_RUN_VALIDITY` |
| `empty_report` | Frozen diagnosis report is empty or only opening narration before the first tool call | `WARNING_RUN_VALIDITY` |
| `empty_trace` | No model or tool interaction in `messages.jsonl` | `ERROR_EMPTY_TRACE` at any rate (blocks pack and validate) |
| `truncated_final_turn` | Last LLM turn of a phase hit the output limit (`finish_reason: length`, `stop_reason: max_tokens`, or output tokens equal to `max_tokens` with no text) | `ERROR_RUN_VALIDITY` above the release's `max_harness_rate` |
| `max_steps_exhausted` | Diagnosis hit `max_steps`; details record whether a wrap-up report exists | `WARNING_RUN_VALIDITY` |
| `fault_absent_at_cleanup` | A `fault_presence_recheck` before cleanup read `absent` | `WARNING_FAULT_ABSENT` (keeps the recorded trial score) |
| `infra_error` | Trial failed to start, lacks ground truth, or has `score_status=infra_error` | `ERROR_RUN_VALIDITY` above the release's `max_harness_rate` |

`HARNESS_FLAGS = (truncated_final_turn, infra_error)`; `DEFAULT_MAX_HARNESS_RATE = 0.05`. The `infra_error` flag is distinct from the `infra_error` score status: a trial can carry the flag without that status. Design intent: harness flags indicate a broken harness rather than agent skill, so a small rate is tolerated; warning flags reflect agent behavior and must stay in the scored package.

## Package layouts

### Scores package (GitHub)

```text
{YYYYMMDD}_{slug}/
  README.md
  metadata.yaml            # info.email null
  contact.age              # contact email, age-encrypted to the maintainer key
  audit.json               # trajectory audit report written during validation
  results/
    identity.yaml          # release version + split, run identity, trajectories_relpath
    metrics.json           # aggregates, status_counts, validity_counts, n_trials_present/expected
    rca_confusion.json     # multi-label GT→predicted edge counts
    trials/{trial_id}/result.json
```

`contact.age` is encrypted to the SSH public key `CONTACT_RECIPIENT` in `contact.py`. Validation checks the ASCII armor, the `age-encryption.org/v1` header, and the `ssh-rsa` recipient tag for that key; it cannot read the address or prove that the payload decrypts. The key holder verifies it by decrypting with [`age`](https://github.com/FiloSottile/age). Install `age`, set `KEY` to the matching private key and `CONTACT` to the checked-out `contact.age`, then run:

```shell
KEY=~/.ssh/id_rsa  # the private key matching CONTACT_RECIPIENT
CONTACT=submissions/0.2.0/20261211_example/contact.age
age -d -i "$KEY" "$CONTACT"
```

To replace the key, change `CONTACT_RECIPIENT`. Packages encrypted earlier then fail validation with `ERROR_METADATA_INVALID` and stay readable only with the old key.

Traces are never stored on GitHub; `identity.yaml` binds the release version and split and points at the Hugging Face trajectories path.

Per-trial `result.json` adds, besides metrics:

- `gt_fault_types`: unique `fault_type` values from the session's `ground_truth.json` `root_causes` (fallback `[problem]`).
- `predicted_fault_types`: unique `fault_type` values from `submission.json` `root_causes`, or `null` when the file is missing or has no pairs.
- `validity_flags`: run-validity flags, empty when clean.

`rca_confusion.json` aggregates multi-label `(gt, predicted)` edges across trials and records `n_missing_prediction` and `missing_prediction_trial_ids`.

### Trajectories package (Hugging Face)

```text
{YYYYMMDD}_{slug}_trajectories/          # local sibling written by submit
  README.md
  metadata.yaml                          # info.email null
  identity.yaml                          # scores_package + trajectories_relpath
  trials/{trial_id}/
    run.json                             # session meta, task text, outcome
    messages.jsonl                       # agent diagnosis + submission transcript
    nika.jsonl                           # NIKA system/workflow events
    ground_truth.json                    # expected root causes
    eval_metrics.json                    # rule-based scores, token/step counters
    submission.json                      # required when outcome=success
```

Only these files are copied from each session directory (`TRAJECTORY_REQUIRED_FILES` + `TRAJECTORY_OPTIONAL_SUCCESS_FILE`). Any path containing a `TRAJECTORY_FORBIDDEN_NAME_FRAGMENTS` entry (packet captures `.pcap`/`.pcapng`, `llm_judge.json`, `sandbox_manifest.json`, `validation-*.json`) raises `ERROR_TRAJECTORY_FORBIDDEN_FILE`. Scores and trajectories must agree on identity, run, and trial set (`ERROR_PACKAGE_PAIR_MISMATCH`).

Maintainers merge Hub PRs after review:

```shell
hf discussions list nika-bench/nika-trajectories --type dataset
hf discussions merge nika-bench/nika-trajectories <N> --yes --type dataset
```

## Metadata and model records

Field meanings belong in the user guide's [metadata reference](../benchmarks/leaderboard-submission.md#metadatayaml). `meta_input.py` normalizes public harness names and derives package names; run identity retains the NIKA agent ID.

`hf_model.py` records the resolved repository, commit, and revision source in `agent.extra`. See [Record the open-weight model](../benchmarks/leaderboard-submission.md#record-the-open-weight-model) for discovery rules and required overrides.

## Trajectory audit and ranking

The leaderboard ranks entries by the original `mean_rca_f1`. Paired validation computes `scores.rca_f1_audited` in `audit.json` with the same release tasks, objectives, slices and trial counts. It passes copies of flagged trials with zero RCA F1 to `aggregate_trial_results`. The original trial results and `metrics.json` stay unchanged.

The deterministic auditor uses the [reviewed knowledge base](../../src/nika/audit/kb_data/). An open blocking rule or a confirmed regression of a fixed blocking rule contributes every matching trial to `flagged_trials`, keyed by trial ID. Each match records the rule ID, title and cited steps. A trial can match multiple rules and counts only once. Trial-level findings can have no step. Warnings, model findings and proposed rules have no effect on either score.

The report identifies the loaded rules by `kb_revision`, the SHA-256 digest of the serialized knowledge base. To compare entries within a benchmark revision, [repeat paired validation](../benchmarks/leaderboard-submission.md#audit-recorded-evidence) from one auditor commit and check that the digests match. CI records its NIKA commit in `auditor_commit` and replays the audit. The packaged `audit.json` is published with the entry in the scores package, and the CI report is the validation artifact linked from the scores PR. The packaged report may come from an older rule set, but it must cite every blocking hit CI finds and must not claim a higher audited score. Older reports without the revision cannot supply a comparable audited score.

A blocking verdict raises `WARNING_TRAJECTORY_AUDIT`. A maintainer must decide whether to merge a flagged PR. See [automatic trajectory review](../benchmarks/leaderboard-submission.md#automatic-trajectory-review) for appeals and rule adoption.

## Leaderboard-side processing

The leaderboard repository maintains the model catalog and prices usage after scores merge. NIKA supplies packed token counts and model metadata. Display names and price calculations are documented in [How the website prices runs](../benchmarks/leaderboard-submission.md#how-the-website-prices-runs).

## Review checklists

### GitHub scores PR

- Official release run; local pack/validate passed.
- Required metadata filled; README describes the system. Decrypt `contact.age` and check that the address is real and belongs to the submitter; validation cannot read it. Packages created before `CONTACT_REQUIRED_SINCE` in `contact.py` have no `contact.age`.
- The entry follows the [submission rules](../benchmarks/leaderboard-submission.md#submission-rules); several attempts per task are disclosed in the README.
- Code, project/report links, public harness name, and tools match the run.
- Open-weight model: `agent.extra.hf_repo` and `hf_revision` match the served model.
- `model-metadata` check passes (new model → `pending`); CI `validate` green.
- Path is `submissions/<version>/{YYYYMMDD}_{slug}/`.

### Hugging Face trajectories PR

- Path is `trajectories/<version>/{YYYYMMDD}_{slug}/`.
- Paired scores PR exists and is linked.
- Trial set matches `case_count × n_trials`.
- No secrets or absolute machine paths.
- Maintainer merges the Hub PR after review.
