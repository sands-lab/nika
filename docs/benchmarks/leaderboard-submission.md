# 🏆 Leaderboard submission

Publish the result of an official benchmark release run on the NIKA leaderboard. One command packs the run, validates it, and opens two pull requests:

| Package | Contents | Destination |
| --- | --- | --- |
| **Scores** | Metrics for every trial | GitHub PR to [`sands-lab/nika-leaderboard`](https://github.com/sands-lab/nika-leaderboard) |
| **Trajectories** | Each trial's agent transcript and events | Hugging Face dataset PR to [`nika-bench/nika-trajectories`](https://huggingface.co/datasets/nika-bench/nika-trajectories) |

## Before you start

- A finished `nika benchmark run --release …` against a current (non-deprecated) benchmark release that has a published official reference (a `v<version>` Git tag or registered pre-tag reference; see [`ERROR_RELEASE_UNAVAILABLE`](#error_release_unavailable) if validation reports the version is not yet published).
- For an engine-pinned release (such as `0.2.1`), Docker on the machine running `submit` or `validate` (including `--dry-run`) and the release's pinned `engine.tag` commit in local Git history (unless the manifest sets `engine.image` and that image is available locally or pullable), because packing and validation resolve `engine.tag` locally and query the pinned engine for the official trial list; see [Benchmark configuration](benchmark-configuration.md#benchmark-release-nika-bench021) and [`ERROR_RELEASE_UNAVAILABLE`](#error_release_unavailable) if local engine resolution fails.
- Authenticated [`gh`](https://cli.github.com/) access (`gh auth login`, or `GH_TOKEN` with `repo` scope).
- Hugging Face authentication through `hf auth login`, or `HF_TOKEN` in the environment or the repository-root `.env`. The token must permit proposing dataset changes.

> [!IMPORTANT]
> The run must include every trial the release defines for its split. Agent failures and timeouts count as finished trials with a zero score. Retry infrastructure failures. For grading errors, repair the grading inputs and regrade the saved submissions.
>
> Optional [vendor-twin](benchmark-configuration.md#optional-vendor-twin-tasks) tasks are the exception. A package can leave out a router platform's twins. Once it includes one twin of a platform, it must include every twin of that platform in the split.

**Terms** (see the [glossary](../../GLOSSARY.md)):

- **Benchmark release**: a published, unchanging set of **tasks**, such as `0.2.1` (a patch of benchmark revision `0.2`), split into Dev and Test sets. Patches within the same benchmark revision share identical tasks, ground truth, and scoring so their results stay comparable.
- **Trial**: one scored run of a task. The release defines how many trials each task needs.
- **Scores package** and **trajectories package**: the two submissions above.
- **`metadata.yaml`**: the entry's name, authors, contact email, model, and agent harness. See [its fields](#metadatayaml).

## Submission rules

The network environments run on your machine, next to their ground truth, so validation alone cannot show that a run was fair. By submitting, you accept these rules:

- **Use only what the harness provides.** During a trial, the agent may use only the task description and the tools the harness exposes. It must not read release files, ground truth, failure-injection parameters, or other run artifacts, and no person may help it.
- **Submit the logs recorded during the run.** The transcripts and NIKA events must be the ones NIKA wrote while the trials ran. Do not edit, filter, or regenerate them. `submit` removes host paths and private keys, and validation rejects recognized credential patterns; check the logs yourself for anything else you cannot publish, and rerun rather than edit. `submit` refuses logs that changed after their trial ended.
- **Report the whole run.** Submit every trial of one official release run. Do not select the best of several runs or attempts by score. If your system produces several answers per task, set `agent.attempts` and describe in the README how it chooses its final answer without the ground truth.
- **Disclose the system.** The default command fills in the model and harness and includes the provider when the run records it. If you customize the harness, use `nika leaderboard template` and `--submission`. List custom tools, skills, and harness optimizations in `metadata.yaml` (`agent.tools`, `agent.skills`, `agent.optimization_methods`). Describe custom prompts and answer selection in the README. A report (`info.report`) and an affiliation (`info.org`) are optional but help readers judge the entry.
- **Support verification.** Maintainers may ask for what they need to rerun a sample of trials. If you dispute an [audit finding](#automatic-trajectory-review), cite the rule, trial and relevant steps in the scores PR.

A blocking audit finding requires a maintainer to decide whether to merge the entry. A finding alone does not establish a violation. Maintainers reject confirmed violations and remove published entries that violate the rules with a public note.

## 🚀 Submit

```shell
uv run nika leaderboard submit --result_dir results/my-run \
  --name "My Agent" --authors "Your Name" --email "you@example.com"
```

The command:

- generates `metadata.yaml` from your name, your authors, your contact email, and the model and agent framework recorded in the run, and a short README without the email;
- packs and validates both packages, then checks both accounts;
- opens the GitHub PR (labeled `leaderboard-submit`) and the Hugging Face PR, and prints both URLs.

Maintainers review and merge the PRs; the command never merges them.

> [!TIP]
> Add `--dry-run` to pack and validate locally without remote authentication. It prints both destination paths.

> [!NOTE]
> This form creates minimal metadata. Review the entry's code link, project links, and harness display name before publishing, or use custom metadata.

## ✏️ Submit with custom metadata

To add a longer README, code links, tools, or skills, write the metadata yourself and pass `--submission` instead of `--name`, `--authors`, and `--email`:

```shell
nika leaderboard template -o results/my-run/submission
# edit metadata.yaml and README.md

nika leaderboard submit --result_dir results/my-run \
  --submission results/my-run/submission
```

## Options

| Flag | Effect |
| --- | --- |
| `--dry-run` | Pack and validate without opening PRs |
| `--hf-model org/name`, `--hf-revision <commit\|branch\|tag>`, `--proprietary` | Identify the model; see [Record the open-weight model](#record-the-open-weight-model) |
| `--draft` | Open the GitHub PR as a draft |
| `--skip-github`, `--skip-trajectories` | Skip one of the two PRs |
| `--title`, `--body` | Set the GitHub PR title and summary. NIKA appends the [submission rules](#submission-rules) notice. |
| `--repo`, `--traj-repo` | Target another scores repository or trajectories dataset |
| `--release-source local` | Check against this checkout's release files when offline; leaderboard CI still uses the official release |
| `--skip-validate` | Skip local checks only; GitHub CI still validates scores |

## ⚠️ If an upload fails

An upload can fail after the GitHub PR opens, for example because of a network error or missing Hub permissions. The error prints the existing PR URL. Retry with the flags the error prints:

```shell
nika leaderboard submit … --skip-github --out <original-scores-package-directory>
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

When a custom endpoint served the model under its Hugging Face ID, as vLLM does by default, `submit` finds the repository from the run's `model` and needs no flags. It records the repository's latest revision at submit time and prints it. If the run served an older commit, branch, or tag, pass `--hf-revision`; `submit` stores its commit SHA.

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

The original RCA F1 remains the official score and determines rank. The audit report provides a separate **audited RCA F1**. It uses the same aggregation, with each trial that triggered a blocking rule counted as zero. Warnings and model review findings leave both scores unchanged.

`submit` includes the audit report in the scores package. To repeat the checks against a scores package and downloaded trajectories, run:

```shell
uv run nika leaderboard validate <scores-package> \
  --fetch-trajectories --audit-out audit.json --audit-repo .
```

The download selects the merged trajectories or their open Hub PR, pins its commit, and records that revision in the audit report. For local paired data, use `--trajectories <dir>`. Validation also discovers an existing sibling directory. If no trajectories are available, scores-only validation reports that the audit did not run.

In `audit.json`, `flagged_trials` lists each trial with a blocking hit, the [reviewed rules](../../src/nika/audit/kb_data/) it triggered and any cited steps. `trials` holds per-trial detector evidence, including warnings; findings from aggregate metrics or harness drift appear under `known_issues` or `leads` instead. Step numbers are zero-based positions in the parsed transcript, not model generations; the matching hit under `trials` gives the transcript line when available.

Compare audited scores only between entries from the same split and benchmark revision whose reports have the same `kb_revision`. Check `unsupported_checks` first: a rule that needs the run's recorded source commit is skipped when the auditing checkout lacks it. To recompute entries under one set of rules, run the command above from the same NIKA checkout for each entry.

### Automatic trajectory review

Leaderboard CI validates each changed entry against its paired trajectories and reviews the recorded agent behavior. New audits use the latest merged knowledge base. Model review requires a completed trajectory audit and no detected secrets in the scores package. Validation errors still fail the entry check even when model review runs.

Follow the audit comment on the scores PR to download `audit.json` from the validation run. If the verdict is `block`, a maintainer must decide whether to accept the entry and merge it manually.

Maintainers review proposed rules before adoption and resolve appeals. Individual trials do not require manual review. For reviewer setup and workflow maintenance, see [Run leaderboard submission audits](../development/testing.md#run-leaderboard-submission-audits).


`submit` runs the same checks as leaderboard CI. You need the details below only when a check fails. It verifies that:

- Identity and trial IDs match the official reference for the run's exact release version. When the run's recorded NIKA commit is available, its task definitions and release settings must match too; an unavailable commit produces a warning. For a patch release (such as `0.2.1`), validation also checks that tasks, ground truth, and scoring match the revision's base release (`0.2.0`); engine commit updates across patches are allowed.
- Every mandatory trial and every trial for each included vendor platform is present, and the package metrics match the per-trial results. Trials that are not `scored` count as 0 in primary means.
- No trial ended with a scoring error. Each trial's `score_status` in its `run.json` is `grading_error` when grading failed, or `infra_error` when the environment, LLM API, or MCP failed. Rerun completed `infra_error` trials as described in [Rerun trials with `infra_error`](../operations/cli-reference.md#rerun-infra-error-trials); for `grading_error`, repair the grading inputs and regrade (see [trial `score_status`](root-cause-evaluation.md#trial-score_status)).
- Each trial's transcript records model or tool activity, and harness flags meet the [per-flag rate limits](#error_run_validity).
- The trajectories package has the required per-trial files and the same trial set.
- `metadata.yaml` has every required field, and the contact email is encrypted for the maintainers rather than shown in plain text.
- Package text contains no recognized credential patterns or absolute paths. You remain responsible for anything else you publish.
- Paired per-trial metrics agree, and the deterministic trajectory audit checks recorded tool use, harness consistency, and known shortcuts.

[Root-cause ground truth and scoring](root-cause-evaluation.md#score-a-submission) describes per-trial metrics and aggregation.

An `empty_trace` flag rejects the submission regardless of its rate. Packing and trajectory validation check the original trial artifacts. Scores validation checks the packaged flags. The `truncated_final_turn` and `infra_error` validity flags reject validation when either flag's rate exceeds the release's harness limit, `evaluation.validity.max_harness_rate` in its manifest (5% when the release declares none). The `no_submission`, `empty_report`, `max_steps_exhausted`, and [`fault_absent_at_cleanup`](#warning_fault_absent) flags are warnings.

## Validation errors

Each finding has a stable code, a cause, and a fix. To check a packed scores package as leaderboard CI does:

```shell
uv run nika leaderboard validate results/my-run/20261027_codex_gpt_6_astra
```

`--format json` prints a machine-readable report and `--format markdown` prints a pull request comment section; both include the release commit the package was checked against. The command exits with status 1 when the package has errors. For offline checks, `--release-source local` uses this checkout's release files; leaderboard CI independently checks the official reference.

### `ERROR_RELEASE_DRIFT`

The package was produced with task definitions that differ from the official release, usually because the NIKA checkout used for the run is older or newer than the release. The error lists the changed tasks and the official commit. Fetch that commit and create a separate checkout before rerunning. Use the reported commit for legacy releases too; they have no release tag. If the release manifest pins a separate `engine.tag` commit, verify that it resolves in the recovery checkout (`git rev-parse --verify "<engine.tag>^{commit}"`) and fetch its maintenance branch (using `git fetch --unshallow origin <branch>` on a shallow clone; see [Benchmark configuration](benchmark-configuration.md#benchmark-release-nika-bench021) for `0.2.1`) if missing. Install that checkout's dependencies and restore the original agent implementation. Prepare a compatible run config with the original model revision, provider, serving and harness settings, including any options previously supplied on the command line. Pass its absolute path as `<original-run-config>` below, configure the original provider's credentials, and run into a new result directory. Keep the original results:

```shell
git fetch origin <official-commit>
git worktree add <release-checkout> <official-commit>
cd <release-checkout>
# If the release manifest pins a separate engine.tag commit not yet present locally,
# verify and fetch its maintenance branch first (see Benchmark configuration).
uv sync
uv run nika benchmark run --release <version> --split <split> \
  --run-config <original-run-config> --result_dir <new-results>
```

### `ERROR_TRIALS_MISSING`

Some task × trial slots of the release have no result. Resume the run until every trial finishes, then pack again. For a platform's vendor twins, resume with every twin of that platform selected; see [Optional vendor-twin tasks](benchmark-configuration.md#optional-vendor-twin-tasks).

### `ERROR_TRIALS_UNEXPECTED`

The package contains trials that the release does not define, for example from another split or an ad-hoc run. Pack again from the release run directory.

### `ERROR_RELEASE_UNAVAILABLE`

NIKA could not read the official release or list its official trials. Check the error details and choose the matching recovery path:

- **GitHub unreachable**: restore connectivity and retry.
- **No published reference**: check that you selected the intended version; maintainers must publish its reference before official submission is available.
- **Pinned engine failed locally** (for example when submitting a run finished on a remote lab host): verify that Docker is running and accessible on the machine running `submit` or `validate`, and if the error reports a missing Git reference, verify and fetch the pinned engine commit as described in [Benchmark configuration](benchmark-configuration.md#benchmark-release-nika-bench021).

### `ERROR_BENCHMARK_MISMATCH`

The package identity (including `benchmark.revision` when present) or the release settings at the run's recorded NIKA commit differ from the official release, or an official patch release differs from its benchmark revision's base release in tasks, ground truth, or scoring. Engine commit updates across patch releases within a revision do not cause this error. The error lists the differences; choose the matching recovery path:

- **Package-only identity mismatch** (such as a mismatched `benchmark.revision` in `results/identity.yaml`): rerun your original `nika leaderboard submit` command with the same `--result_dir` and metadata options, adding `--dry-run`, to repack and validate locally without rerunning trials, then submit once validation passes.
- **Producer-commit release drift** (release definitions at the run's recorded commit differ from the official release): follow [release-drift recovery](#error_release_drift) to rerun the original agent and model configuration against the official definitions, then pack that run.
- **Official patch-to-base mismatch** (an official patch release differs from its revision's base release): do not rerun first; report the mismatch to maintainers so the published release references can be inspected.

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

Some completed trials still have `score_status=infra_error` after the run's retries. A plain `--resume` reruns them only while another selected trial is pending; follow [Rerun trials with `infra_error`](../operations/cli-reference.md#rerun-infra-error-trials) to replace them.

### `ERROR_RUN_VALIDITY`

The rate of at least one harness flag (`truncated_final_turn` or `infra_error`) exceeds the release's harness limit (`evaluation.validity.max_harness_rate`, 5% by default). NIKA evaluates each flag's rate separately. Rates at or below the limit produce warnings; residual `score_status=infra_error` is independently rejected by [`ERROR_INFRA_ERROR`](#error_infra_error). Fix the reported harness problem, such as the output token limit, and rerun the affected trials.

### `ERROR_UNOFFICIAL_RUN`

The run was not started with `nika benchmark run --release`, so `run.official` is false.

### `ERROR_SECRET_FOUND`

Package text contains a possible credential or an absolute host path. If it is in `metadata.yaml` or `README.md`, remove it there and pack again. If a recorded log contains it, do not edit the log, which raises [`ERROR_TRACE_EDITED`](#error_trace_edited); fix its source and rerun the affected trials.

### `ERROR_TRAJECTORY_AUDIT`

The packaged `audit.json` omits a blocking hit that the CI audit found, or claims a higher audited RCA F1. A blocking hit alone does not cause this error, and an audit made with an older rule set passes as long as it hides no CI finding. Download the validation run’s `audit.json` for your entry. Check that `trajectory_source.path` and `trajectory_source.revision` identify the trajectories you submitted. If they match, replace only the scores package’s `audit.json` with that report and update the PR. If they differ, ask a maintainer to check the pairing.

### `WARNING_TRAJECTORY_AUDIT`

Inspect the rule, trial and steps in `audit.json`. You can submit the entry. A blocking finding affects only audited RCA F1 and requires a maintainer to merge the PR.

### `WARNING_TRAJECTORY_AUDIT_NOT_RUN`

No paired trajectories were available. Pass `--trajectories <dir>` or `--fetch-trajectories` to validate the recorded evidence too.

### `ERROR_PACKAGE_INCOMPLETE`

A required package file or directory is missing, or the package contains symbolic links. Pack again from the original result files with `nika leaderboard submit --dry-run` and the original metadata options.

### `ERROR_METADATA_INVALID`

`metadata.yaml` is invalid YAML, has a missing or empty required value, an invalid field type or name, or an invalid contact email. The same code reports a missing encrypted contact email and a package that shows the email in plain text. Compare your `metadata.yaml` with `nika leaderboard template` and the field named in the error, then pack again with `submit` instead of editing package files.

### `ERROR_IDENTITY_INVALID`

`identity.yaml` does not match the package schema, usually because it was edited by hand or written by a NIKA version with another schema. Pack again.

### `ERROR_RESULTS_INVALID`

Pack again from the original run directory if a package file fails schema validation or a trial directory has the wrong name. For releases after benchmark revision `0.2`, NIKA also checks the task, trial index, environment, and failure against the release. If repacking reproduces an identity mismatch, compare the original trial with the official task and follow the [release drift recovery steps](#error_release_drift) for any changed tasks.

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

### `WARNING_NON_DEFAULT_PRIMARY`

The release declares a primary metric other than `rca_f1`. No action is needed when the release defines it.
