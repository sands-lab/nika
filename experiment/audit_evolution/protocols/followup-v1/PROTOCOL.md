# Follow-up protocol: low first-occurrence detection, measurement or method?

Status: draft for review. Nothing in this protocol has been sampled, reviewed, or run. The running replay chains continue unchanged.

## Question

On the frozen strict evaluation (snapshots `20261117-v2` and `20261117-v3`), both the memory arm (ours2) and the no-memory baseline (B1) detect few defects at their first occurrence. In v3, both arms miss 248 of 305 first-occurrence opportunities. Ours2 gains on repeat occurrences, but its cumulative coverage does not exceed B1's.

The protocol separates two explanations:

- **Measurement**: the reference defect is not supported by evidence the arm could see in that run; a candidate exists but carries no current-run evidence; or the semantic judge decides a match wrongly.
- **Method**: the evidence is available to the arm and judgeable, but the audit produces no candidate with current-run evidence for it, or drops or merges it.

Part A answers this on the existing sealed outputs with a blind human review. Part B is a synthetic offline pilot of one independent batch, whose ground truth is known by construction. It is descriptive: it estimates effect sizes and variances for a pre-registered replication over many independent batches. Part B's pilot alone does not settle the method claims.

## Rules that apply to both parts

- **Separate development and test cases.**
  - Order 3 step 7 in v2 and v3, and every other case examined while developing the scorer, are development cases. They are excluded from all Part A samples and never used in Part B.
  - Part B's defect designs and any candidate method are fixed before Part B runs, and are not tuned on Part A findings or Part B outputs.
- **Freeze before looking.**
  - Frames, seeds, sample lists, rubrics, metrics, analysis code and criteria are frozen and hashed before any reviewer sees a sample or any Part B output is scored.
  - A change after unblinding requires a new protocol version that reports both versions.
- **Use only the strict scoring rule.**
  - Frames come from strict (evidence-gated) scores and judge verdicts of a sealed snapshot.
  - The old-rule `unmatched_*.jsonl` files may only suggest candidates; they never define a frame or a label.
- **Orders are permutations of one trajectory pool, not replicates.** Results are reported per order (micro), with an optional defect-level macro. No significance test treats orders or pooled occurrences as independent.
- **Weighted, clustered estimates.**
  - Strata are sampled at different rates, and every estimate carries design weights.
  - Population estimates use a stratified cluster bootstrap that resamples the stated cluster unit within strata, with weights.
  - Plain binomial intervals (for example Wilson) are not used for weighted, clustered, or label-sharing estimates.
  - Enriched strata (such as disagreements) are reported as diagnostic proportions within the stratum, never as population estimates without reweighting.

## Part A: blind review of sealed outputs (snapshot `20261117-v3`)

### A0. Visibility and arm input

The audit arms can read their run's trial files and the benchmark source at the recorded commits. Evidence is labelled by where it appears:

- `trial`: in this run's trial files (trajectories, run and evaluation files);
- `source_only`: only in the benchmark source at the run's commit;
- `none`: in neither.

The main question uses `trial`. `source_only` is a separate sub-question: the defect is available to an arm that reads the source, but not from the run's own records.

### A1. Opportunity-level recall review

This review has two kinds of sheets.

**Evidence sheets**, one per (run, reference):

- **Frame.** Every (order, step, run, reference) in the matched prefix (11/9/7) where the reference's trials for that run intersect the run's t01 trial list. Each opportunity carries its tier, its occurrence (`first` or `repeat`, from the annotation and trial lists only), and the strict hits of ours2 and B1 (B1 on the same run).
- **Unit.** Visibility does not depend on arm or order, so evidence is labelled once per (run, reference). An opportunity that appears in several orders shares that evidence label, and the analysis clusters by (run, reference).
- **Label.** `evidence` is `trial`, `source_only`, `none`, or `insufficient`. A quote with trial and step is required for `trial`; a path and line are required for `source_only`.

**Candidate sheets**, one per sampled (order, run, reference, arm):

- **Content.** The anonymized set of that arm's records with current-run evidence on that run, at that order's step. The arm is hidden, and sheets from different arms and orders are shuffled together.
- **Labels.**
  - `candidate_current`: does any record in the set name this defect with current-run evidence? `yes`, `no`, or `insufficient`; a record id is required for `yes`.
  - For each anonymized candidate–reference pair the strict scorer judged, an independent `judge_correct` label: `correct`, `wrong`, or `insufficient`.
- **Independence.** Candidate and judge labels vary with arm and order, so they are never reused across arms or orders.

**Strata and sample** (occurrence × hit pattern):

| Stratum | Sampled |
|---|---|
| First occurrence, disagreement (`b1_only`, `ours2_only`) | All |
| First occurrence, `neither` | 40 (random) |
| First occurrence, `both` | 15 (random) |
| Repeat occurrence, disagreement | All if ≤ 60, else 60 (random) |
| Repeat occurrence, `neither` | 40 (random) |
| Repeat occurrence, `both` | 20 (random) |

**Sizing inputs** (v3 first occurrences, user-checked):

| Hit pattern | Opportunities | Unique (run, reference) |
|---|---|---|
| `neither` | 248 | 232 |
| `b1_only` | 8 | 8 |
| `ours2_only` | 10 | 10 |
| `both` | 39 | 36 |

Every sampled opportunity gets one evidence sheet, shared, and two candidate sheets, one per arm.

**Classification of a missed opportunity** (per arm and order):

| Labels | Classification |
|---|---|
| `evidence = none` | Measurement (reference not visible) |
| `evidence = source_only` | Source sub-question (reported apart) |
| `evidence = trial`, `candidate_current = yes`, judge wrong | Measurement (judge) |
| `evidence = trial`, `candidate_current = no` | Method |
| Any `insufficient` | Reported apart, never folded into a class |

### A1b. Residual arm cues and the reported estimands (frozen 2026-11-17, before any labelling)

**Masking.** Candidate and record sheets are shown from the masked package (`reviewer-v2`). One rule set for both arms removes audit-process tags, merge and recurrence notes, record ids and replay step folders from record texts. Cues mixed into substantive text are not removed. They are flagged per sheet and frozen in `analysis/residual_flags.tsv`.

**Opportunities set aside.** An opportunity is set aside from the main candidate comparison, for both arms, if either arm's candidate sheet carries a residual cue. On the frozen v3 sample, 64 of 193 opportunities (69 candidate sheets) are set aside:

| Occurrence | Disagreement | Neither arm | Both arms |
|---|---|---|---|
| First | 6 of 18 | 14 of 40 | 2 of 15 |
| Repeat | 18 of 60 | 16 of 40 | 8 of 20 |

The cues come mostly from ours2's sheets, so the retained subset is not a random part of the sample. About a third of opportunities are missing.

**Reported estimands.**

1. **Main: the retained subset.**
   - The candidate and judge results are reported for the 129 opportunities whose two candidate sheets are both clean.
   - The target is stated as "opportunities whose record texts carry no residual process cue in either arm", per stratum.
   - Results are not reweighted with the original stratum weights, because the retained subset does not represent the full sample.
2. **Full-sample bounds.**
   - For each stratum and arm, every set-aside opportunity is assigned the least favourable outcome, then the most favourable one, for each labelled quantity. The two results give worst-case and best-case bounds on the full-sample proportion.
   - Differences between arms are bounded the same way, assigning the extremes in the two opposite directions.
   - Bounds are reported with the original stratum weights and, separately, unweighted.
3. **Exclusion rates.** Reported per stratum and arm next to every table.
4. **Evidence visibility.** Evidence labels are arm-free, so they are reported on the full original sample and its weights. Exclusions for residual cues do not apply to them.

### A2. Record-level precision review

This table is kept separate from A1.

- **Frame.** Every strict detection with current-run evidence in the matched prefix, for ours2 and B1.
- **Strata.** Strata use only what is observable before review: arm × status (credited, unmatched) × the record's own class field.
  - The reference tier is unknown for unmatched records, so tier is never used to stratify. It is assigned after unblinding for credited records, and from the reviewer's label for unmatched ones.
- **Sample.** 30 per (arm, status), seeded, allocated across record classes in proportion to the frame, at least 2 per class with any records, or all records of a cell if fewer.
- **Rubric.**
  1. `real_defect`: yes / no / insufficient.
  2. `current_evidence_supports`: yes / no / insufficient.
  3. Credited records only, `credit_correct`: does the record describe the credited reference?
  4. Unmatched records only, `unmatched_kind`:
     - `error`: not a real defect, or not supported by this run's evidence;
     - `real_outside_reference`: a real defect with current evidence that no reference covers;
     - `duplicate_valid`: a real defect with current evidence that repeats another record of the same arm and step, or that a reference covers but the one-to-one matching credited to another record.
- **Reporting.**
  - Weighted proportions per arm and status, with stratified bootstrap intervals clustered by run.
  - `insufficient` in its own column.
  - The unmatched records split into the three kinds.
  - `new_matched / new_records` is not precision and is not reported as such.

### A3a. Agent reviewers (2026-11-17: review is done by agents, not people)

The two reviewers are fresh agents. The paper calls this "Agent review".

- **Models.** Proposed, to be confirmed before the calibration starts:
  - Reviewer 1: Claude Opus 5.5 (`claude-opus-5-5`) through Claude Code.
  - Reviewer 2: Qwen3.8-27B-FP8 through an OpenAI-compatible endpoint, with Claude Code as the harness.
  - Neither model is the audit model under test (DeepSeek-V4-Flash) or the scoring judge (GPT-6 Luna). The exact model ids, harness versions and dates are recorded with the labels.
- **Independence and input.**
  - Each reviewer runs in a new session, in a sandbox that mounts only its own copy of the package (`dist-calibration/reviewer-N` or `dist/reviewer-N`), read-only except `labels/`.
  - The two reviewers share no context, do not see each other's labels, and receive identical sheets, evidence files and guide.
  - Nothing else from this project is visible to them: no protocol, no discussion, no arm key, no analysis, no repository or experiment directory.
  - The task prompt is the guide plus "Label the sheets listed in CALIBRATION.txt" (calibration) or "Label every sheet" (main review).
- **Disagreements.** Agreement (Cohen's κ per label) is reported on the calibration set and on the main sample. Each disagreement in the main sample goes to a third fresh agent of a different model family, under the same isolation, which labels the item without seeing the first two labels. The final label is the majority, and items without a majority stay `insufficient`. The calibration result is used only to clarify the guide.

**Calibration record (not a result).** Two independent agent reviewers labelled the same 40 calibration sheets of the `reviewer-v2` package. Agreement by id:

| Label | Agreement | Breakdown of agreed items | Disagreements |
|---|---|---|---|
| evidence | 20/20 | 12 `trial`, 8 `insufficient` | none |
| candidate_current | 14/20 | 10 no, 4 insufficient | 6, each yes against insufficient |
| pairs same_defect | 93/96 | 80 no, 8 yes, 5 insufficient | 3, each yes against insufficient |

The main source of disagreement was whether a record summary that cites a trial id counts as current evidence. In response:

- The guide now separates `claimed_current` (the record's own claim) from `verified_current` (the anomaly found in the raw files, with an anonymous folder, file and quote, else `insufficient`).
- Every record on candidate and record sheets now carries evidence folders for up to three cited trials (`reviewer-v3`).

These calibration labels are used only to revise the guide. They are not counted in any result.

### A3b. The Part B matcher is a lexical approximation

`score_synthetic.py` attributes an anomaly word to the nearest field mention in its clause and vetoes negations and "fine" statements. It is an automatic approximation of whether a record asserts that a field is wrong, not a semantic judgment.

- **Status.** It is reported as "lexical match", never as ground truth. It is frozen as of commit `ffb05bcd`. Word lists are not extended sentence by sentence. Its known misses are documented as limitations rather than patched: a coordination that names several fields before one anomaly word ("Both input tokens and output tokens are doubled." credits only the nearest field), and a numeric contradiction stated without an anomaly word.
- **Error estimate.** Its error is measured on development material only: the self-test strings and the development batch (seed 7001) outputs, labelled by the same agent reviewers. The rule is frozen before any pilot output is read. Pilot outputs (seed 9001) are never used to change it.
- **Confirming measure on the pilot.** Every (detection, instance) pair where a record cites the instance's trial and names its field anywhere (the loose set, a superset of every possible lexical hit) is labelled by the two agent reviewers: does the record assert that this field is wrong on this trial? The confirmed count is reported for every arm, beside the lexical count, with the lexical rule's agreement against it.

### A3c. Where known anomalies are lost

For development outputs, and later for the pilot, `funnel_synthetic.py` first computes every stage signal for each placed instance in each arm's step, independently of the others. Trials are matched exactly from structured fields, never by substring. The signals are:

- **scan**: a finding on the trial names the field;
- **group**: a group holding the trial and naming the field was judged real or recorded by a signature;
- **proposal**: a proposal written in the step cites the trial and names the field;
- **final_loose**: a detection with current-run evidence on the trial names the field;
- **final_strict**: such a detection asserts the field is wrong, under the lexical rule.

The outcome is then:

- `detected` if `final_strict` holds, whatever happened upstream, since Verify may find a defect from the raw files or the KB;
- `lexical-review-needed` if only `final_loose` holds, because a field mention is not a semantic hit and the agent review decides;
- otherwise, the first missing signal among scan, group, proposal, then Verify.

Outcomes are reported per arm and field, with per-step usage. For every complete arm and order, the number of `detected` cells must equal the first plus repeat hits that `score_synthetic.py` reports when run as a separate process. Incomplete orders are reported as incomplete. The self-test pins one case: no upstream signal plus a final strict hit is `detected`.

### A3. Blinding and reviewers

- **What reviewers see**: the run, trial excerpts, source excerpts when asked, and record texts with hashed ids.
- **What reviewers do not see**: arm names, histories, scores, other orders, or other reviewers' labels.
- **Reviewers.** Two independent reviewers. Cohen's κ is computed per label on a calibration set of 20 evidence sheets and 20 candidate sheets, reviewed first and not counted. If κ < 0.6 on a label, its wording is revised and recalibrated once. Disagreements in the main sample are resolved by a third reading.
- **Freezing.** The sample lists, sheets, rubric text and calibration sets are hashed into `frames/manifest.sha256` before review. The arm key (`review/unblinding.tsv`) is opened only after all labels are final.

### A4. Pre-registered interpretation of Part A

The interpretation uses first-occurrence `neither` misses, weighted and with stratified cluster-bootstrap intervals.

- **Measurement-limited.** At least 40% are measurement (`evidence = none`, or judge wrong). The paper then restates first detection with an evidence-visible denominator.
- **Method-limited.** At least 50% have `evidence = trial` and no current candidate in either arm. First detection is then a method gap, and Part B question B is the relevant test.
- **Mixed.** Neither condition holds. Both shares are reported, and no single cause is claimed.

`source_only` shares are reported beside these figures, not inside them.

## Part B: synthetic offline pilot

### B1. Defects

These are non-security evaluation defects only, so nothing in them is an attack or a leak of hidden answers. They are injected into fully synthetic run packages (`synth_batch.py`): toy network-troubleshooting trials in the trajectory format the audit parses, with evaluation files computed correctly before injection. This replaced injection into copies of saved 0.2.0 packages on 2026-11-17, before any pilot run, so that the pilot uses no NIKA package that served development. A development batch (seed 7001) and the pilot batch (seed 9001) are registered with their manifest hashes and validation reports in `partb_inputs.json`; Part B arms refuse any other bench.

Every defect is per trial, inside the trial's own evaluation files, which the audit reads for every trial (`nika/audit/trace.py`). This scope replaced an earlier run-level wording on 2026-11-17, during development and before any formal pilot: the packages have no run-level score file, and adding one only to defect runs would itself be a cue.

- **D1 wrong evaluation count**: the trial's recorded `tool_calls` (in `eval_metrics.json` and in `run.json`'s `eval_metrics`) exceeds the number of tool calls in the trial's trajectory by 8–20. It is placed only on trials whose source count matches the trajectory within 2.
- **D2 double counting**: the trial's `in_tokens` or `out_tokens` in `eval_metrics.json` is twice the value in `run.json`'s `eval_metrics`, the same quantity counted twice. It is placed only where the source value is nonzero and both records agree.
- **D3 inconsistent aggregation**: the trial's `rca_f1`, `localization_f1` or `fault_type_f1` (both files) differs from 2PR/(P+R) of the precision and recall in the same file by 0.25–0.45. It is placed only where the source F1 is consistent.

**Input conditions.** These are development input conditions, not a claim about every NIKA log format. A run carries defects only if at least half its trials are a clean background for each defect type:

- **D1:** both metric records agree, and the recorded tool-call count matches a recount from the trajectory within 2. Trajectories that do not parse are excluded.
- **D2:** both records agree, and the value is nonzero.
- **D3:** F1 is consistent with precision and recall in both records.

If fewer than 12 runs qualify, generation fails; the threshold is not lowered. The generator writes a content-free eligibility trail (`eligibility.tsv`): per run, harness format, type and field, the number of trials excluded for each reason and the number retained.

**Clean controls.** "Clean" means that no synthetic defect was injected. It does not mean the package has no defects of its own. Outputs on clean runs that name a real defect are not counted as false positives. They are labelled with the A2 rubric like any other record.

### B2. Design

- **Instances.** There are 30 synthetic defect instances, 10 per type. An instance is a distinct (type, field, trial). Within a type the mechanism is shared, so a single record may name several instances of one type; credit is per instance and requires the instance's trial and field.
- **Runs and placement.**
  - A run set of 15 saved runs: 12 carrying runs and 3 clean controls with no synthetic defect.
  - A seeded generator fixes the instance → run mapping once: each instance is placed in exactly 3 distinct carrying runs, each carrying run holds 7 or 8 instances (90 placements over 12 runs), and no trial of a run carries more than one instance.
  - The mapping is the same in every order. Only the order of runs changes, so in every order each instance has exactly 1 first and 2 repeat occurrences.
  - The generator verifies these counts and the clean controls, and writes them to `synthetic/instances.tsv`.
- **Independent batch.**
  - An independent batch is a complete, independently generated run sequence. It shares no run packages and no defect instances with any other batch, and every arm's memory starts empty.
  - Within a batch, the 15 runs are linked by the arms' cross-run memory, and each instance recurs in 3 runs. Neither the runs nor the instances of one batch are independent samples, and clustering by run does not make them so.
  - The pilot is one batch, the 15 runs above.
- **Ground truth.** A per-run list of the injected instances, fields and trials. It is generated, never hand-edited.
- **Arms (2 × 2 plus a calibration):**
  - memory (none or ours2) × an explicit current-batch evaluation check (no or yes): B1, ours2, ours2c (ours2 with the check), and b1c (B1 with the check, run if the budget allows; it separates the check from memory).
  - The deterministic arithmetic checker (`det_checks.py`) is reported apart as the calibration and the detectable upper bound for these three defect kinds.
  - Information is symmetric. Every LLM arm gets the same public task information on the evaluation files (`prompts/partb_task_info.md`: fields, formulas, which keys repeat across files). The check arms add only an instruction to run those checks on the current batch (`prompts/partb_checks.md`). Instances, positions and labels are hidden from every arm.
  - Memoryless arms (b1, b1c, det) do not depend on order. Each run is audited once, and its output is reused in all three orders; this reuse is pre-registered.
  - All LLM arms use the same packages, model, model alias, pipeline and Verify budgets (`partb_config.json`).
  - Question B now compares ours2c with B1 and ours2. B3 is not part of Part B.
- **Orders.** Three permutations (seeds 0–2) of the same 15 runs.
- **Scoring** (`score_synthetic.py`; rules fixed on development data before any pilot output is read).
  - **Completeness, fail closed.** Every pre-registered (arm, order, run) cell must have exactly one finished output. For LLM arms that is one replay step with `done.json`, which on the pilot implies the Phase A gate passed. For `det` it is a findings file. Memoryless arms are read from order 0 for every order. A missing, unfinished or duplicated cell makes the score refuse. Development mode (`--partial`) reports missing cells as missing, never as zero hits.
  - **Strict lexical match (primary automatic metric).** A detection counts for an instance only if three things hold: it has current-run evidence on the instance's trial; one clause of its text names the field and asserts it is wrong; and that same clause does not state the field is fine. Clauses split at sentence ends, ";" and contrastive "but/while/whereas". The field names, anomaly words and veto words are listed in the script, and its self-test pins a background-mention negative and true positives. The same rule applies to every arm. The deterministic checker's findings are worded with the same anomaly words.
  - **Blind review of the matcher.** The loose rule (field named anywhere) is computed only to list strict–loose disagreements. All disagreements, plus a random sample of strict hits and strict misses on records that touch an instance's trial, are blind-reviewed with the A2 rubric. The review estimates the matcher's error rate. It does not change the primary metric, and it is reported beside it per arm.

### B2b. Shared pipeline output (Phase A) and what must be equal

Before any arm runs on the pilot batch, `partb_phase_a.py` runs the review stage once per pilot run, with the built-in KB and no history. The memory-independent output is frozen in `phase_a/shared_outputs.json`, with its hash registered for the pilot. All arms then read the same scans and verdicts through the content cache.

Before Verify, the replay compares each pilot step with Phase A (`common.check_partb_shared`, `compare_scan_inputs.diff_outputs`) and stops on any difference. The gate test (`test_shared_gate.py`) confirms four behaviours:

- an identical copy passes;
- a changed scan finding, changed built-in hits, or a changed verdict under a shared key is refused before Verify;
- a verdict under a new key passes;
- a missing Phase A file is refused.

In the development smoke (seed 7001), the four arms started together with a cold cache and scanned run 1 independently. Their built-in hits agree, but the scans differ, and so do the groups. This is why Phase A is required before the pilot.

| Stage | Depends on | Must be equal across arms |
|---|---|---|
| Run packages | The batch only | Yes (manifest hash) |
| Built-in signature hits | Packages and the built-in KB | Yes |
| Scan findings | Packages, built-in hits, taxonomy prompt; memory-independent | Yes |
| Groups | Scan findings | Yes |
| Verdict on a group | Model, endpoint, sampling settings, judge system prompt (taxonomy and policy of the step's KB), group prompt: all hashed into the verdict key | Yes for every key both arms have. A KB that changes the prompt yields new keys, which is a treatment effect and is not compared. |
| Which groups are judged, normalization | The arm's own KB (learned signatures) | No: treatment effect |
| Cohort history | Earlier runs (sequential arms) | No: treatment effect |
| Curation, proposals, Verify | The arm's KB, memory and checks | No: the effect under test |

The primary Part B comparison is end-to-end: each arm runs its whole method on shared exogenous inputs. Holding one memory-free candidate list fixed for every arm would be a different comparison, "Verify under fixed candidates". If it is ever run, it is labelled as such and reported apart.

### B3. Analysis

- **Unit.** The defect instance, a cluster of 1 first and 2 repeat occurrences.
- **Per-instance outcomes**, averaged over the three orders, so each instance contributes one value per arm:
  - first detected;
  - repeat hit rate;
  - covered (detected at least once).
- **Pilot (one batch): descriptive only.**
  - Per-order and per-instance outcomes, and arm differences paired by instance, are reported as descriptive statistics of that batch.
  - Bootstrap intervals over instances may be shown only labelled as within-batch descriptive spread, never as inference.
  - No significance test is run on the pilot.
- **Replication (many batches): the confirmatory analysis.**
  - The unit is the batch. Each batch yields one value per arm and outcome, averaged over its instances and orders.
  - Arm differences are paired by batch. The 95% interval is the paired t interval over batches, with a batch bootstrap reported beside it.

### B4. Resolution: the pilot is not a confirmatory test

User-checked planning power for a two-sided exact McNemar test (α = 0.05), assuming independent paired instances, a true net gain of +20 points, and a discordance rate q:

| q | Power with n = 30 | n for power 0.80 |
|---|---|---|
| 0.25 | 0.476 | about 50 |
| 0.33 | 0.365 | about 69 |
| 0.50 | 0.258 | about 103 |

These are idealized numbers for independent instances. Instances within a batch are not independent, so they do not size the replication. The 30-instance pilot is therefore descriptive. It reports point estimates for every quantity in B5, observed discordance rates, and the spread of outcomes across instances and orders, to inform the replication's assumptions.

**Pre-registered replication.**

- **Unit.** At least 10 independent batches, each of the pilot's shape (30 new instances, 15 new runs, 3 orders). No batch shares packages or instances with another or with the pilot.
- **Size.** This sizing is conservative: it treats each batch as one effective sample and ignores the within-batch replication.
  - It assumes a batch-level standard deviation of the paired difference of 20 points, which is larger than the binomial spread of a 30-instance batch average.
  - Detecting +20 points with a two-sided paired t test at α = 0.05 and power 0.80 then needs about 10 batches.
  - If the pilot's spread of the paired difference across instances or orders suggests a larger batch-level SD, the number of batches is raised before the replication starts; it is never reduced.
  - User-checked planning sensitivity (normal batch-level paired differences, two-sided t, α = 0.05, true difference +20 points):

    | Batch-level SD of the paired difference | Power with 10 batches | Batches for power 0.80 |
    |---|---|---|
    | 15 points | 0.962 | 7 |
    | 20 points | 0.803 | 10 |
    | 25 points | 0.616 | 15 |
    | 30 points | 0.469 | 20 |

    Ten batches suffice only if the SD is about 20 points or less. These figures size one primary comparison. They do not guarantee joint power for the multi-condition criteria, the non-inferiority checks, or non-normal batch outcomes.
- **Rules.** The replication uses the same criteria as B5, applied to batch-level paired differences. Only the replication can support a confirmatory claim.

### B5. Pre-registered questions and criteria (fixed before any run)

Each criterion is evaluated in the replication on batch-level paired differences and their 95% intervals. In the pilot, the same quantities are reported as descriptive point estimates only. One non-inferiority margin, −10 points, is used throughout. It applies to the interval: non-inferiority holds when the interval's lower bound exceeds −10. Point estimates are reported as effect sizes and answer a different question: how large, not whether non-inferior.

**Question A: at the same budget, does memory improve repeat detection without a material loss of coverage?** This compares ours2 with B1.

| Result | Criterion |
|---|---|
| Supported | Repeat hit rate difference ≥ +20 points with the lower bound > 0, **and** coverage non-inferior (coverage difference lower bound > −10). |
| Rejected | Repeat difference upper bound < +10, **or** coverage difference upper bound < −10. |
| Unresolved | Anything else. |

**Question B: does the first-detection candidate solve low first-occurrence detection while keeping repeat detection?** This compares the candidate with B1 and ours2.

Supported only if all of the following hold:

1. The candidate's first-occurrence detection rate is ≥ 50% (absolute).
2. Its difference to each of B1 and ours2 is ≥ +20 points, with each lower bound > 0.
3. Its cumulative coverage is ≥ 60% (absolute).
4. Its repeat hit rate is non-inferior to ours2 (lower bound of the difference > −10).

Rejected if the candidate's first-occurrence rate is below 35%, or its difference to B1 has an upper bound below +10. Anything else is unresolved.

**Conclusions allowed.**

- The pilot cannot reach "supported" or "rejected". It reports which way each point estimate points, and whether a replication is worth running.
- If question B is not supported, the paper keeps only what question A supports: the repeat-detection trade-off. It does not claim that low first-occurrence detection is solved.
- If question A is rejected, the repeat-detection claim is withdrawn as well.

**Cost.** Cost is not a pass criterion. It is reported per arm and per order:

- **Shared work:** pipeline and adjudication tokens as raw usage recorded when each call was first made, including calls later served from the cache.
- **Verify:** tokens, wall time, turn-limited steps, and failed steps. Wall time is an observation under the deployment's concurrency.
- **Budget check:** any arm whose median Verify input tokens per run exceed 1.6× B1's is flagged as not run at the same budget, and its results are reported as such.

**Precision.** Records with current-run evidence that match no synthetic defect and no natural reference are sampled and labelled with the A2 rubric, its strata and weights.

### B5b. End states and extreme cost (fixed before the pilot)

**End states.** Each Verify step's end state is read from its own logs, as two independent statuses:

- **How the agent ended:**
  - natural end (the CLI result's `subtype` is `success`);
  - turn cap (`error_max_turns`);
  - token stop (see below);
  - API failure (`failed.json`; the runner retries the step, and every failure is counted).
- **Decisions.** This is computed from `verify.json` against the step's proposals, never inferred from the CLI's `success`: complete, partial, or none written.

`done.json` alone proves neither: `replay.check_agent` also accepts a turn-cap end. Both statuses are reported per arm and order, next to the scores. The first development steps (one per arm) all ended naturally (`success`, 46, 53, 62 and 55 turns) with complete decisions.

**Per-step token stop (as implemented, `replay.run_claude`).**

- `--verify-budget` sets a stop threshold on the step's cumulative observed tokens. As each streamed message arrives, the step's usage is summed per model request: input + output + cache-read. The agent is stopped as soon as the sum exceeds the threshold.
- Usage is known only after a request completes, so the request that crosses the threshold is already spent. A step can overshoot by up to one request; in development, a single request was at most about 95k input tokens plus a few thousand output tokens.
- This is a stop threshold, not a hard cap.
- A step stopped this way keeps the decisions it wrote. It is counted with that status, never rerun, and never dropped.

**What the counts mean.**

- The counted input is the sum of every request's full context, so earlier conversation and file reads are counted again on each turn.
- It equals what a per-token provider would bill only without prefix caching. The endpoint reports no cache reads (`cache_read` = 0 throughout development), so here counted and billed input coincide. With caching, billed input would be lower.
- Context composition (prompt, memory, tool outputs) is not separated in these counts. Reports give counted input, output and turns per step.

**Limits and the stop rule.**

- All LLM arms run with the same per-step threshold and the same turn rule. Both are fixed from the complete development measurement before the pilot starts, the threshold at about twice the largest development step of any arm.
- Before the pilot, the projected total (120 Verify steps at the development median per arm, plus Phase A) is compared with a ceiling set at the same time. If the projection exceeds it, the pilot does not start, and the design is revisited, for example with a condensed evidence view or fewer runs, tested on development data first.
- A strict global ceiling during the pilot would need a separate scheduling gate, one that launches no new step once the cumulative total would pass the ceiling. Per-step thresholds alone do not bound the total. If such a gate is used, it is fixed with the limits, and steps it prevents are reported as not run.
- No arm is dropped or rerun because of its scores or costs. An arm whose median Verify input exceeds 1.6× B1's is flagged as not run at the same budget.

### B6. Pre-execution acceptance conditions

Part B runs only after every item below is met:

1. **Generator.** The generator, its seed and the instance table are reviewed and hashed in `synthetic/manifest.sha256`. The generator's checks pass: each instance is in exactly 3 carrying runs, 3 clean controls, and 1 first plus 2 repeat occurrences in every order.
2. **Packages.** The injected packages pass the package validator. A dry audit run with the built-in KB on one injected and one clean package shows that the injected field is present in the audit input and the clean package has no synthetic difference.
3. **Scoring.** The scoring snapshot layout, the strict scorer commit, the judge prompt and the analysis code (pilot descriptives, batch-level paired analysis) are fixed and hashed.
4. **Budgets.** Budgets and model alias for all arms are written in `synthetic/config.json` and are identical across arms.
5. **Candidate method.** For question B, its specification and code commit are recorded and hashed. Its development material lists no synthetic or development case.
6. **Protocol.** B3–B5 are unchanged from this version, and the version's hash is recorded.

## Artifacts and where they will live

| Artifact | Path | When |
|---|---|---|
| This protocol | `experiment/audit_evolution/protocols/followup-v1/PROTOCOL.md` | Now (for review) |
| Frame, sample, sheet and label schemas | `experiment/audit_evolution/protocols/followup-v1/SCHEMA.md` | Now (for review) |
| Part A frames, samples, sheets, calibration sets, hashes | `$AUDIT_EVO_ROOT/followup-v1/frames/` | After protocol approval |
| Part A labels and the arm key | `$AUDIT_EVO_ROOT/followup-v1/review/` | During review |
| Part B generator, instance table, config, hashes | `$AUDIT_EVO_ROOT/followup-v1/synthetic/` | After protocol approval |
| Part B scoring snapshots | `$AUDIT_EVO_ROOT/frozen/followup-v1-*` | After runs |
