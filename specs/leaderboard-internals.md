---
scope:
  - src/nika/workflows/leaderboard/**
  - src/nika/audit/**
  - src/nika/inspect/**
tests:
  - tests/leaderboard/test_pack_validate.py
  - tests/nika/inspect/test_inspect_viewer.py
status: implemented
---

# Leaderboard submission internals

This contract specifies `nika leaderboard` packaging, validation, release-drift checks, deterministic `audit.json` ranking, and the Inspect session viewer. For submission commands and metadata fields, see [Leaderboard submission](../docs/benchmarks/leaderboard-submission.md). For reviewer response caching and submission-audit CI jobs, see [Review runners](review-runners.md).

## Module map

Packaging and validation live under [`src/nika/workflows/leaderboard/`](../src/nika/workflows/leaderboard/):

| Module | Responsibility |
| --- | --- |
| `submit.py` | Orchestrates pack, validate, account checks, GitHub PR, and Hugging Face PR; stops before any remote step on local failure. |
| `pack.py` | Builds paired scores and trajectories packages from a finished release run. |
| [`package_reader.py`](../src/nika/workflows/leaderboard/package_reader.py) | Rejects symlinks, validates required files and trial directories, and loads public metadata and identity. |
| `validate.py` | Local and CI validation of scores packages (identity, coverage, aggregates, score status, run validity, secrets). |
| `validate_trajectories.py` | Validates trajectories packages (required/forbidden files, JSONL parsing, trial-set pairing). |
| `release_check.py` | Compares package or result-dir trial IDs and release settings against the official release. |
| `issues.py` | Stable finding codes (`ERROR_*`, `WARNING_*`) with severity derived from prefix and doc anchor links. |
| `trial_results.py` | Shared `TrialResult` builder used by both leaderboard packing and offline eval so metrics stay identical. |
| `aggregate.py` | Computes `metrics.json` and `rca_confusion.json` aggregates. |
| `contact.py` | Encrypts contact email into `contact.age` and verifies the maintainer recipient tag. |
| `meta_input.py` | `metadata.yaml` and `README.md` templates, public harness map, and package slug derivation. |
| `hf_model.py` | Resolves and pins open-weight Hugging Face repo and revision into `agent.extra`. |
| `schema.py` | Package schemas, `ScoreStatus`, required/optional/forbidden trajectory file rules. |
| `secrets.py` | Scans package text for credentials and absolute host paths. |
| `github_cli.py`, `hf_cli.py`, `remote.py`, `hf_remote.py` | Thin GitHub (`sands-lab/nika-leaderboard`) and Hugging Face (`nika-bench/nika-trajectories`) wrappers and constants. |

Run-validity flags live in [`src/nika/evaluator/validity.py`](../src/nika/evaluator/validity.py) and score status in [`src/nika/evaluator/score_status.py`](../src/nika/evaluator/score_status.py).

## Code-and-docs coupling invariants

- Every `ERROR_*` and `WARNING_*` code in `issues.py` links to its lower-cased anchor in `docs/benchmarks/leaderboard-submission.md` (`### \`CODE\``, with no extra words or emoji). Adding or renaming a code requires updating both together.
- Keep the guide's `## Validation errors` heading plain (`#validation-errors` is linked from `docs/operations/cli-reference.md`).
- Keep packing and offline eval numerically identical by deriving outcomes and metrics exclusively in `trial_results.py`.

## Local package replacement

Before replacing a [package pair](../src/nika/workflows/leaderboard/pack.py), resolve parent paths to verify both destinations are distinct and never overwrite the source run, original trials, or submission template. Reject symlinks as output directories, symlinks inside old packages, and unrelated files; accept only empty destinations or recognized packages from the same run. Stage both packages completely before replacing either destination, preserve existing permission restrictions, serialize publication across writers, restore both previous directories on rename failure (retaining the backup path in the error if restoration fails), and reject conflicting publication flags before packing. Verify with [`tests/leaderboard/test_pack_validate.py`](../tests/leaderboard/test_pack_validate.py).

## Submit flow and package naming

1. Resolve metadata from `--submission <dir>` or `--name`/`--authors`/`--email`.
2. Resolve and pin any open-weight model (`hf_model.py`; stops before packing if unresolved).
3. Verify each trial's `trace_seal` in `run.json` (`messages.jsonl` must match exact byte length and SHA-256; `nika.jsonl` may grow from regrading; any edit or missing seal in a sealed run raises `ERROR_TRACE_EDITED`; unsealed legacy runs skip the check), then pack scores into `{result_dir}/{YYYYMMDD}_{slug}/` (or `--out`) and trajectories into `{YYYYMMDD}_{slug}_trajectories/`.
4. Validate both packages unless `--skip-validate` (GitHub CI always validates).
5. Check `gh` and Hugging Face credentials (`--dry-run` stops before remote auth).
6. Open the GitHub PR under `submissions/<release_version>/{YYYYMMDD}_{slug}/` with label `leaderboard-submit` (creating or reusing a fork via `github_cli.ensure_fork` when needed).
7. Open the Hugging Face dataset PR under `trajectories/<release_version>/{YYYYMMDD}_{slug}/` (same slug, no `_trajectories` suffix). If the Hub upload fails after the GitHub PR opens, print the GitHub PR URL and retry command (`--skip-github --out <original-scores-dir>`) so trajectories keep the original package name. Never auto-merge.

Package directories follow `YYYYMMDD_<framework>_<model>` (lowercase ASCII joined by underscores, validated on `--out`), using the normalized public harness name from `meta_input.py` (`cli.claude` to `claude_code`, `cli.codex` to `codex`, `cli.opencode` to `opencode`, `cli.dsh` to `deepseek_harness`, `byo.langgraph` to `react`) while run identity preserves the internal NIKA agent ID.

## Release identity and drift

Invalid UTF-8 or YAML in `identity.yaml` produces `ERROR_IDENTITY_INVALID` for the validated package and `ERROR_PACKAGE_PAIR_MISMATCH` for a paired scores package without echoing raw parser excerpts ([`tests/leaderboard/test_pack_validate.py`](../tests/leaderboard/test_pack_validate.py)).

Validation compares expected trials and release settings against the official `benchmark/releases/<version>/` files in `sands-lab/nika` (`v<version>` tags or the published references in [VERSIONING.md](../VERSIONING.md#releases-and-reproducibility)):

- `nika benchmark run --release` warns and prompts before running if local release files differ from official files.
- `submit` and `validate` default to official release files; `--release-source local` adds `WARNING_LOCAL_RELEASE` and does not establish official conformance.
- `release_check.py` emits `ERROR_RELEASE_DRIFT` once per task when all expected trials are absent while same-stem trials with a different hash exist, or when release files at `nika_git_commit` differ from the official definition ([recovery steps](../docs/benchmarks/leaderboard-submission.md#error_release_drift)). Missing commits emit `WARNING_RUN_COMMIT_UNVERIFIED`. Changed release settings at the recorded producer commit emit `ERROR_BENCHMARK_MISMATCH` in both scores and trajectory validation even when all task IDs match.

## Coverage and scoring

Pinned release engines, scoring IDs, aggregation modes (`trial` vs `task`), and `score_status` derivation are defined in [Release scoring](contracts/scoring.md) and [Counted agent failures](contracts/lifecycle-protocol.md#counted-agent-failures); vendor-twin eligibility and split rules live in [Benchmark construction](benchmark-construction.md#dev-and-test-splits).

Leaderboard validation enforces these submission rules on top of those contracts:

- Every mandatory task and repeat in the release split must be present (`0.1.0` and `0.2.0` use fixed denominator `case_count * n_trials`). For releases with optional vendor twins, including any twin of a vendor requires every twin of that vendor in both packages ([`tests/leaderboard/test_release_aggregation.py`](../tests/leaderboard/test_release_aggregation.py)).
- Every scored trial must carry a `scoring_id` matching the release manifest. Validation recomputes aggregates (including `case_consistency`) from packed trial results, counting non-`scored` trials as zero.
- Any `grading_error` or residual `infra_error` score status rejects the package regardless of rate (`ERROR_GRADING_ERROR`, `ERROR_INFRA_ERROR`); regrade or retry before packing ([rerun infra errors](../docs/operations/cli-reference.md#rerun-infra-error-trials)).
- [Submission regrading](../src/nika/audit/regrade.py) independently regrades answers in a private staging directory holding only `submission.json` and `ground_truth.json`, reusing one trusted pinned engine for the package and stopping on untrusted images, unknown releases, or conflicting versions.

## Run-validity flags

[`nika.evaluator.validity`](../src/nika/evaluator/validity.py) derives per-trial flags from `messages.jsonl`, `submission.json`, `nika.jsonl`, and `run.json` (stored in `eval_metrics.json`, each `result.json`, and `metrics.json` `validity_counts`):

| Flag | Trigger | Validation finding |
| --- | --- | --- |
| `no_submission` | No readable `submission.json` with a `root_causes` list | `WARNING_RUN_VALIDITY` |
| `empty_report` | Frozen diagnosis report is empty or opening narration before the first tool call | `WARNING_RUN_VALIDITY` |
| `empty_trace` | No model or tool interaction in `messages.jsonl` | `ERROR_EMPTY_TRACE` at any rate (blocks pack and validate) |
| `truncated_final_turn` | Last LLM turn hit output limit (`finish_reason: length`, `stop_reason: max_tokens`, or output tokens equal `max_tokens` with no text) | `ERROR_RUN_VALIDITY` above release `max_harness_rate` (default 5%) |
| `max_steps_exhausted` | Diagnosis hit `max_steps` | `WARNING_RUN_VALIDITY` |
| `fault_absent_at_cleanup` | Pre-cleanup `fault_presence_recheck` read `absent` | `WARNING_FAULT_ABSENT` (keeps recorded score) |
| `infra_error` | Trial failed to start, lacks ground truth, or has `score_status=infra_error` | `ERROR_RUN_VALIDITY` above release `max_harness_rate` (default 5%) |

`HARNESS_FLAGS = (truncated_final_turn, infra_error)` tolerates a small rate (default `DEFAULT_MAX_HARNESS_RATE = 0.05`) because harness faults reflect tooling rather than agent skill, whereas warning flags reflect agent behavior and stay in the scored package.

## Package layouts

### Scores package (GitHub)

```text
{YYYYMMDD}_{slug}/
  README.md
  metadata.yaml            # info.email null
  contact.age              # contact email, age-encrypted to CONTACT_RECIPIENT
  audit.json               # deterministic trajectory audit report
  results/
    identity.yaml          # release version + split, run identity, trajectories_relpath
    metrics.json           # aggregates, status_counts, validity_counts, n_trials_present/expected
    rca_confusion.json     # multi-label GT->predicted edge counts and missing_prediction_trial_ids
    trials/{trial_id}/result.json
```

Every scores package must include `contact.age` encrypted to `CONTACT_RECIPIENT` in `contact.py`. Validation checks ASCII armor, the `age-encryption.org/v1` header, and the `ssh-rsa` recipient tag; maintainers verify decryption with `age -d -i "$KEY" "$CONTACT"`. Changing `CONTACT_RECIPIENT` causes earlier packages to fail with `ERROR_METADATA_INVALID`.

In each `result.json`, [`TrialResult`](../src/nika/workflows/leaderboard/schema.py) serializes Python field `failure` as `problem`, preserves numeric/null `metrics` (forbidding reserved frontend fields as engine scores), records optional topology `node_count` and `link_count` captured [before telemetry attachment](../src/nika/execution/env_start.py), and records `gt_fault_types`, `predicted_fault_types`, and `validity_flags`.

### Trajectories package (Hugging Face)

```text
{YYYYMMDD}_{slug}_trajectories/
  README.md
  metadata.yaml
  identity.yaml
  trials/{trial_id}/
    run.json
    messages.jsonl
    nika.jsonl
    ground_truth.json
    eval_metrics.json
    submission.json        # required when outcome=success
```

[Session discovery](../src/nika/utils/session_artifacts.py) skips nested packaged exports (`identity.yaml` + `metadata.yaml` + `trials/` without top-level `run.json`) so summaries never double-count trials and regrading never mutates exports, while direct opening still works. Only `TRAJECTORY_REQUIRED_FILES` and `TRAJECTORY_OPTIONAL_SUCCESS_FILE` are copied; paths matching `TRAJECTORY_FORBIDDEN_NAME_FRAGMENTS` (`packet_captures`, `.pcap`, `.pcapng`, `llm_judge.json`, `sandbox_manifest.json`, `validation-contract.json`, `validation-results.json`, `validation-failure-effect.json`, `batfish-validation`) raise `ERROR_TRAJECTORY_FORBIDDEN_FILE`, and score/trajectory mismatches raise `ERROR_PACKAGE_PAIR_MISMATCH`.

Metadata field definitions and open-weight pinning rules live in [metadata reference](../docs/benchmarks/leaderboard-submission.md#metadatayaml) and [open-weight model recording](../docs/benchmarks/leaderboard-submission.md#record-the-open-weight-model). The leaderboard repo prices runs after merge ([pricing docs](../docs/benchmarks/leaderboard-submission.md#how-the-website-prices-runs)).

## Trajectory audit and ranking

The leaderboard ranks entries by original `mean_rca_f1`. Paired validation also computes `scores.rca_f1_audited` in `audit.json` over the exact same release tasks, objectives, slices, and trial counts by passing copies of flagged trials with zero RCA F1 to `aggregate_trial_results`, leaving `metrics.json` and trial results untouched.

The deterministic auditor evaluates the [reviewed knowledge base](../src/nika/audit/kb_data/). Open blocking rules and confirmed regressions of fixed blocking rules populate `flagged_trials` (keyed by trial ID, recording rule ID, title, and cited steps; multi-rule hits count once per trial). Warnings, model findings, and proposed rules do not affect either score.

`audit.json` pins loaded rules via `kb_revision` (SHA-256 of the serialized KB) and `auditor_commit`. Packaged `audit.json` may come from an older KB revision, but it must cite every blocking hit CI finds and must not claim a higher audited score; older reports without `kb_revision` cannot supply a comparable audited score. A blocking verdict emits `WARNING_TRAJECTORY_AUDIT` for maintainer decision ([audit workflow](../docs/benchmarks/leaderboard-submission.md#audit-recorded-evidence) and [automatic trajectory review](../docs/benchmarks/leaderboard-submission.md#automatic-trajectory-review)).

## Session viewer

[`nika.inspect.catalog`](../src/nika/inspect/catalog.py) resolves session keys by preferring a direct path under the selected results root, otherwise matching stored session IDs and directory names in one directory scan per request (with only a unique directory name breaking multi-match ties). Single ambiguous lookups return HTTP 409; batch `/api/llm-stats` requests omit unresolved and ambiguous keys and return each resolved key once. IDs longer than filename limits still match stored session IDs.

For session inspection, skip malformed JSONL records on the timeline while preserving raw text in the raw view, continue through subsequent records, replace isolated Unicode surrogates with U+FFFD in responses while preserving valid Unicode and original files, read regular files only, omit sessions with invalid summary metrics from listings (returning HTTP 404 on detail lookup), and keep the last valid progress on invalid schedule events. Verify with [`tests/nika/inspect/test_inspect_viewer.py`](../tests/nika/inspect/test_inspect_viewer.py) and [`tests/nika/inspect/test_inspect_timeline.py`](../tests/nika/inspect/test_inspect_timeline.py).

For UI edits under [`src/nika/inspect/www`](../src/nika/inspect/www), use Node.js 18+, develop with `npm run dev` proxying `/api` to `nika inspect --no-open` (port 7580), and commit the rebuilt `dist/` from `npm run build`.

## Maintainer review checklists

- **GitHub scores PR**: Path `submissions/<version>/{YYYYMMDD}_{slug}/`; official release run with green `validate` and `model-metadata` checks; valid `README.md`, metadata, disclosed multi-attempt runs ([submission rules](../docs/benchmarks/leaderboard-submission.md#submission-rules)), and open-weight `hf_repo`/`hf_revision`; decrypt `contact.age` to verify a real submitter address.
- **Hugging Face trajectories PR**: Path `trajectories/<version>/{YYYYMMDD}_{slug}/`; linked to paired scores PR; matching trial IDs satisfying [Coverage and scoring](#coverage-and-scoring); zero secrets or absolute host paths; merge via `hf discussions merge nika-bench/nika-trajectories <N> --yes --type dataset`.
