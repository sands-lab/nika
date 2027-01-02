# 🏆 Leaderboard submission

Publish the result of an official benchmark release run on the NIKA leaderboard. The submission command validates the run and opens two pull requests.

| Package | Contents | Destination |
| --- | --- | --- |
| **Scores** | Metrics for every trial | GitHub PR to [`sands-lab/nika-leaderboard`](https://github.com/sands-lab/nika-leaderboard) |
| **Trajectories** | Each trial's agent transcript and events | Hugging Face dataset PR to [`nika-bench/nika-trajectories`](https://huggingface.co/datasets/nika-bench/nika-trajectories) |

## Before you start

- A finished `nika benchmark run --release …` against a published benchmark release.
- Authenticated [`gh`](https://cli.github.com/) access (`gh auth login`, or `GH_TOKEN` with `repo` scope).
- Hugging Face authentication through `hf auth login`, or `HF_TOKEN` in the environment or the repository-root `.env`. The token must permit proposing dataset changes.

> [!IMPORTANT]
> The run must include every trial the release defines for its split. Agent failures and timeouts count as finished trials with a zero score. Retry infrastructure failures. For grading errors, repair the grading inputs and regrade the saved submissions.
>
> Optional [vendor-twin](benchmark-configuration.md#optional-vendor-twin-tasks) tasks are the exception. A package can leave out a router platform's twins. Once it includes one twin of a platform, it must include every twin of that platform in the split.

## Submission rules

The network environments run on your machine, next to their ground truth, so validation alone cannot show that a run was fair. By submitting, you accept the following rules.

- **Use only what the harness provides.** During a trial, the agent may use only the task description and the tools the harness exposes. It must not read release files, ground truth, failure-injection parameters, or other run artifacts, and no person may help it.
- **Submit the logs recorded during the run.** The transcripts and NIKA events must be the ones NIKA wrote while the trials ran. Do not edit, filter, or regenerate them. `submit` removes host paths and private keys, and validation rejects recognized credential patterns; check the logs yourself for anything else you cannot publish, and rerun rather than edit. `submit` refuses logs that changed after their trial ended.
- **Report the whole run.** Submit every trial of one official release run. Do not select the best of several runs or attempts by score. If your system produces several answers per task, set `agent.attempts` and describe in the README how it chooses its final answer without the ground truth.
- **Disclose the system.** Name the model and harness, list custom tools, skills, and harness optimizations in [`metadata.yaml`](#metadatayaml) (`agent.tools`, `agent.skills`, `agent.optimization_methods`), and describe custom prompts and answer selection in the README. If your system has any of these, fill these fields with `nika leaderboard template` and `--submission`, as in [Submit with custom metadata](#submit-with-custom-metadata). The default command records only the model and harness. A report (`info.report`) and an affiliation (`info.org`) are optional but help readers judge the entry.
- **Support verification.** Maintainers read trajectories and may ask for what they need to rerun a sample of trials.

Maintainers do not merge an entry that breaks these rules, and they remove a published one with a public note.

## 🚀 Submit

```shell
uv run nika leaderboard submit --result_dir results/my-run \
  --name "My Agent" --authors "Your Name" --email "you@example.com"
```

Add `--dry-run` to build and validate the local packages without signing in to GitHub or Hugging Face. Check the two paths it prints. When you are ready, run the command without `--dry-run` and review both pull requests. Maintainers decide whether to merge them.

A retry can replace packages from the same run. Keep your own files outside both output directories. If NIKA refuses to replace an existing directory, choose a fresh destination with `--out`. Use the same package name in a new parent directory.

Use custom metadata to describe tools, skills, prompts or how the harness chooses an answer.

## Submit with custom metadata

To add a longer README, code links, tools, or skills, write the metadata yourself and pass `--submission` instead of `--name`, `--authors`, and `--email`.

```shell
uv run nika leaderboard template -o results/my-run/submission
# edit metadata.yaml and README.md

uv run nika leaderboard submit --result_dir results/my-run \
  --submission results/my-run/submission
```

## Options

| Flag | Effect |
| --- | --- |
| `--out DIR` | Write scores to `DIR` and trajectories to the sibling `DIR_trajectories` |
| `--hf-model org/name`, `--hf-revision <commit\|branch\|tag>`, `--proprietary` | Identify the model; see [Record the open-weight model](#record-the-open-weight-model) |
| `--draft` | Open the GitHub PR as a draft |
| `--skip-github`, `--skip-trajectories` | Skip one of the two PRs |
| `--title`, `--body` | Set the GitHub PR title and body |
| `--repo`, `--traj-repo` | Target another scores repository or trajectories dataset |
| `--release-source local` | Check against this checkout's release files when offline; leaderboard CI still uses the official release |
| `--skip-validate` | Skip local checks only; GitHub CI still validates scores |

## ⚠️ If an upload fails

An upload can fail after the GitHub PR opens, for example because of a network error or missing Hub permissions. The error shows the existing PR URL and the flags to use when retrying.

```shell
uv run nika leaderboard submit … --skip-github --out <original-scores-package-directory>
```

Trajectories upload under the original package name, even on another date. The directory name must be `YYYYMMDD_<framework>_<model>` in lowercase ASCII words separated by underscores. The framework is the public harness name: `cli.claude` becomes `claude_code`, and LangGraph becomes `react`.

---

# 📚 Reference

The rest of this page is reference material: the files you edit or that `submit` produces, how the leaderboard prices runs, and what to do when validation fails.

## `metadata.yaml`

```yaml
info:
  name: ""            # required; display name
  authors: ""         # required
  org: null
  site: null
  report: null
  logo: null
  email: ""           # required; contact for maintainers
  github: null
agent:
  model: ""           # required
  framework: ""       # required
  attempts: 1         # answers produced per task before choosing one
  tools: []
  skills: []
  # Harness optimizations (not model fine-tunes). Examples: GEPA, skills, Multi-agent
  optimization_methods: []
  tags: []
  extra: {}
```

- `info.email`: an address where maintainers can reach you about the entry. `submit` encrypts it so that only the NIKA maintainers can read it, and refuses a README or metadata that repeats the address. It does not search trajectories for the address, so keep it out of your agent's prompts and logs.
- `info.org` and `info.report`: your affiliation and a paper, technical report, or blog post about the system. Both are optional.
- `info.github`: the agent implementation or library, not the submitter's profile. For NIKA's built-in agents, use `https://github.com/sands-lab/nika`.
- `info.site`: the project site. If `info.site` or `info.report` links the benchmark paper, say so in the README so readers can tell it from an agent report.
- `agent.framework`: the public harness name, such as `Claude Code`, `Codex`, `OpenCode`, `DeepSeek Harness`, or `LangGraph`. The run identity keeps the NIKA agent ID, such as `cli.claude`.
- `agent.attempts`: how many answers your system produces for a task before it chooses the one it submits. Leave it at 1 unless the system samples or retries answers.
- `agent.tools` and `agent.skills`: what the agent used. Copy enabled MCP server names from the run's `tools.allowed_mcp_servers` when appropriate.
- `agent.optimization_methods`: short labels for harness optimizations applied around the model, such as `GEPA`, `skills`, or `Multi-agent`. Weight fine-tuning does not belong here.
- `agent.extra`: the official model repository, the evaluated revision when available, and serving precision or other configuration needed to reproduce the run. Do not guess a revision after the run.

`README.md` is a short description of the system, its authors, and links to code, report, and site.

## Model release dates, prices, and display names

You do not supply release dates or prices. The leaderboard adds them after your scores PR merges, and the website shows the cost as `pending` until then (`n/a` for models with no public quote).

### Record the open-weight model

Open-weight release dates and prices come from the model's Hugging Face repository, so `submit` writes the repository and a pinned commit to `agent.extra`:

```yaml
agent:
  extra:
    hf_repo: nvidia/Qwen3.6-35B-A3B-NVFP4
    hf_revision: 1355db6a052410cfd62085d94b58866fd0f2c3c5
    hf_revision_source: latest   # or: specified
```

When a custom endpoint served the model under its Hugging Face ID, as vLLM does by default, `submit` finds the repository from the run's `model` and needs no flags. It records the repository's latest revision at submit time and prints it. For an older commit, branch, or tag, pass `--hf-model org/repo --hf-revision REVISION`. You can omit `--hf-model` if the submission metadata already sets `agent.extra.hf_repo`. NIKA stores the resolved commit SHA.

`submit` stops before packing when it cannot identify the model, for example when vLLM used `--served-model-name` or Ollama served a library model such as `gpt-oss:120b`. Pass the repository explicitly, or mark a proprietary model behind a custom endpoint:

```shell
uv run nika leaderboard submit --result_dir results/my-run \
  --name "My Agent" --authors "Your Name" --email "you@example.com" \
  --hf-model openai/gpt-oss-120b      # or: --proprietary
```

Runs against a vendor API (`openai`, `anthropic`, `deepseek`) record nothing.

### How the website prices runs

The leaderboard prices proprietary models at vendor API list prices and open-weight models at public hosted-inference quotes. For open weights, this is a reference estimate for hosted inference, not your self-hosted GPU bill. Each run uses the quote current on its package date; the **Current prices** toggle re-prices every run at the latest quote.

The token-priced total is `(input_tokens × input_rate + output_tokens × output_rate) / 1,000,000`, using token counts from the packed run. Cost per run is the cost of one attempt at every task: `total_cost / reported_trials × case_count`. The calculation applies no cache discounts and adds no network emulation or GPU allocation costs.

Chart names combine the model, normalized harness name, optimization methods, and skills. An optimization's `agent.extra.<method>_variant` field adds its variant, such as `gepa_variant: d+s`. Repeated configurations add the split and run identity to stay distinct. The submission detail page keeps your original `info.name`.

## What gets published

`submit` builds both packages from the result directory. You do not edit them.

- **Scores package (GitHub):** your `metadata.yaml` and README, your contact email encrypted for the maintainers, the entry's run identity, the trajectory audit report, and the metrics and result of every trial. It contains no transcripts.
- **Trajectories package (Hugging Face):** your `metadata.yaml` and README, and, for every trial, the agent's transcript, the NIKA events, the ground truth, the scores, and the agent's final answer when it recorded one. Packet captures and judge artifacts are never published.

Both land under `<release_version>/{YYYYMMDD}_{slug}/`, in `submissions/` on GitHub and in `trajectories/` on Hugging Face. The `{slug}` combines the public harness and model names.

## 🔍 How validation works

### Audit recorded evidence

`submit` audits its paired trajectories during validation and includes `audit.json` in the scores package. Local validation reports both `warn` and `block` verdicts as warnings. Neither prevents submission. To repeat the checks, run the following command against a scores package and downloaded trajectories.

```shell
uv run nika leaderboard validate <scores-package> \
  --fetch-trajectories --audit-out audit.json --audit-repo .
```

The download selects the merged trajectories or their open Hub PR, pins its commit, and records that revision in the audit report. For local paired data, use `--trajectories <dir>`. Validation also discovers an existing sibling directory. If no trajectories are available, scores-only validation reports that the audit did not run.

### Automatic trajectory review

The leaderboard ranks submissions by the original RCA F1. The audit also shows RCA F1 with each trial listed in `flagged_trials` scored as zero. Warnings and model review findings leave both scores unchanged.

Open the validation check on your pull request to download the evidence. `audit.json` points to the trials and steps behind each finding. Review each finding. Submissions with blocking hits require a maintainer review before they can merge. To appeal, cite the rule, trial and steps.

CI checks the trial set, release identity, metadata, [scores](root-cause-evaluation.md#score-a-submission) and paired trajectories. If a submission fails, [retry infrastructure errors](benchmark-configuration.md#release-runs-and-retries) or [correct grading inputs](root-cause-evaluation.md#trial-score_status) before submitting again.

An `empty_trace` flag rejects the submission regardless of its rate. Packing and trajectory validation check the original trial artifacts. Scores validation checks the packaged flags. The `truncated_final_turn` and `infra_error` validity flags reject validation when either flag's rate exceeds the release's harness limit, `evaluation.validity.max_harness_rate` in its manifest (5% when the release declares none). The `no_submission`, `empty_report`, `max_steps_exhausted`, and [`fault_absent_at_cleanup`](#warning_fault_absent) flags are warnings.

## Validation errors

Each finding has a stable code, a cause, and a fix. To check a packed scores package as leaderboard CI does:

```shell
uv run nika leaderboard validate results/my-run/20261027_codex_gpt_6_astra
```

`--format json` prints a machine-readable report and `--format markdown` prints a pull request comment section; both include the release commit the package was checked against. The command exits with status 1 when the package has errors. For offline checks, `--release-source local` uses this checkout's release files; leaderboard CI independently checks the official reference.

### `ERROR_RELEASE_DRIFT`

The package was produced with task definitions that differ from the official release, usually because the NIKA checkout used for the run is older or newer than the release. The error lists the changed tasks and the official commit. Fetch that commit and create a separate checkout before rerunning. Install that checkout's dependencies and restore the original agent implementation. Prepare a compatible run config with the original model revision, provider, serving and harness settings, including any options previously supplied on the command line. Pass its absolute path as `<original-run-config>` below, configure the original provider's credentials, and run into a new result directory. Keep the original results:

```shell
git fetch origin <official-commit>
git worktree add <release-checkout> <official-commit>
cd <release-checkout>
uv sync
uv run nika benchmark run --release <version> --split <split> \
  --run-config <original-run-config> --result_dir <new-results>
```

### `ERROR_TRIALS_MISSING`

Some task × trial slots of the release have no result. Resume the run until every trial finishes, then pack again. For a platform's vendor twins, resume with every twin of that platform selected; see [Optional vendor-twin tasks](benchmark-configuration.md#optional-vendor-twin-tasks).

### `ERROR_TRIALS_UNEXPECTED`

The package contains trials that the release does not define, for example from another split or an ad-hoc run. Pack again from the release run directory.

### `ERROR_RELEASE_UNAVAILABLE`

NIKA could not read the official release. If GitHub is unreachable, restore connectivity and retry. If the version has no published reference, check that you selected the intended version; maintainers must publish its reference before official submission is available.

### `ERROR_BENCHMARK_MISMATCH`

The package identity or the release settings at the run's recorded NIKA commit differ from the official release. The error lists the differences. Follow [release-drift recovery](#error_release_drift) to rerun the original agent and model configuration against the official definitions, then pack that run.

### `ERROR_SCORE_MISMATCH`

The package metrics differ from the aggregate NIKA recomputes from the per-trial results. Pack again instead of editing package files.

### `ERROR_GRADING_ERROR`

Some trials have `score_status=grading_error`. Repair the grading inputs and [regrade the saved submissions](root-cause-evaluation.md#run-offline-eval), then pack again. Keep the recorded agent answers.

> [!WARNING]
> This command overwrites metrics for every closed trial under the results directory. To regrade a single repaired trial, add `--session_id ID`. For an engine-pinned run, make the recorded engine image available first.

```shell
uv run nika eval metrics --result_dir results/my-run
```

### `ERROR_INFRA_ERROR`

At least one trial still has `score_status=infra_error`. Fix the infrastructure issue and [resume the run](benchmark-configuration.md#release-runs-and-retries). NIKA retries each affected trial you select, even if only one remains.

### `ERROR_RUN_VALIDITY`

The rate of at least one harness flag (`truncated_final_turn` or `infra_error`) exceeds the release's harness limit (`evaluation.validity.max_harness_rate`, 5% by default). NIKA evaluates each flag's rate separately. Rates at or below the limit produce warnings; residual `score_status=infra_error` is independently rejected by [`ERROR_INFRA_ERROR`](#error_infra_error). Fix the reported harness problem, such as the output token limit, and rerun the affected trials.

### `ERROR_UNOFFICIAL_RUN`

The run was not started with `nika benchmark run --release`, so `run.official` is false.

### `ERROR_SECRET_FOUND`

Package text contains a possible credential or an absolute host path. If it is in `metadata.yaml` or `README.md`, remove it there and pack again. If a recorded log contains it, do not edit the log, which raises [`ERROR_TRACE_EDITED`](#error_trace_edited); fix its source and rerun the affected trials.

### `ERROR_TRAJECTORY_AUDIT`

CI could not verify the packaged `audit.json`. It may omit a blocking hit or report a higher audited score. Check `trajectory_source.path` and `trajectory_source.revision` in the CI report against the submitted trajectories. If they match, replace only the scores package’s `audit.json` with the CI report. Otherwise, contact a maintainer.

### `WARNING_TRAJECTORY_AUDIT`

Review the cited evidence in `audit.json`. Only trials in `flagged_trials` receive a zero in the audited score. A `block` verdict requires maintainer review.

### `WARNING_TRAJECTORY_AUDIT_NOT_RUN`

No paired trajectories were available. Pass `--trajectories <dir>` or `--fetch-trajectories` to validate the recorded evidence too.

### `ERROR_PACKAGE_INCOMPLETE`

A required package file or directory is missing, or the package contains symbolic links. Pack again from the original result files with `nika leaderboard submit --dry-run` and the original metadata options.

### `ERROR_METADATA_INVALID`

`metadata.yaml` is invalid YAML, has a missing or empty required value, an invalid field type or name, or an invalid contact email. The same code reports a missing encrypted contact email and a package that shows the email in plain text. Compare your `metadata.yaml` with `nika leaderboard template` and the field named in the error, then pack again with `submit` instead of editing package files.

### `ERROR_IDENTITY_INVALID`

`identity.yaml` does not match the package schema, usually because it was edited by hand or written by a NIKA version with another schema. Pack again.

### `ERROR_RESULTS_INVALID`

Pack again from the original run directory if a package file fails schema validation or a trial directory has the wrong name. NIKA also checks the task, trial index, environment, and failure against the release. If repacking reproduces an identity mismatch, compare the original trial with the official task and follow the [release drift recovery steps](#error_release_drift) for any changed tasks.

### `ERROR_TRAJECTORY_INVALID`

A trajectory trial lacks one of its [published files](#what-gets-published), or a JSON Lines file does not parse. Pack again.

### `ERROR_TRACE_EDITED`

A transcript or NIKA event log changed after its trial ended, or a trial lost the hashes NIKA recorded in its `run.json` while other trials of the run kept theirs. Only regrading may add lines to the NIKA event log; the transcript must not change. Submit the logs NIKA recorded: restore the original files, or rerun each listed trial with your original benchmark command, the same `--result_dir`, and `--no-resume --task-id <trial id>` in place of other task selectors, then pack again.

### `ERROR_EMPTY_TRACE`

A trial's `messages.jsonl` records no model or tool interaction, usually because the agent failed to start or its harness did not record the trace. The error lists the affected trials and rejects the package at any rate. Fix the agent or harness setup, rerun those trials with `--no-resume --task-id <trial id>`, and pack again.

### `ERROR_TRAJECTORY_FORBIDDEN_FILE`

The trajectories package contains packet captures, validation dumps, or judge artifacts, which are not published. Pack again.

### `ERROR_PACKAGE_PAIR_MISMATCH`

The scores and trajectories packages differ in benchmark identity, run, or trial set. Pack both in one `nika leaderboard submit` call.

### `WARNING_LOCAL_RELEASE`

The package was checked against this checkout's release files (`--release-source local`). Validate without that option before submitting.

### `WARNING_RUN_COMMIT_UNVERIFIED`

The NIKA commit recorded in the package is neither in the local repository nor on GitHub, so NIKA compared trial IDs only. Run from a commit that is on GitHub, or push the commit the run used.

### `WARNING_RUN_VALIDITY`

Review trials with no readable `submission.json`, an empty diagnosis report, or an exhausted step limit.

### `WARNING_FAULT_ABSENT`

The final fault-presence check recorded the fault absent before cleanup. Review the fault timeline and tool calls for scheduled recovery, agent repair, or self-healing. The warning preserves the trial flag and recorded score.
