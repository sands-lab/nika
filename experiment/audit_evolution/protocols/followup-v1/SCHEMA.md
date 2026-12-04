# Schemas for the follow-up protocol

All files are tab-separated, with one header row. Every frame and sample file lists the snapshot and strict-scorer commit it was built from in a sidecar `*.meta.json`, and is hashed into `frames/manifest.sha256` before review.

## Part A frames

### `frames/opportunities.tsv`

This is the full frame: one row per (order, step, run, reference).

| Column | Meaning |
|---|---|
| `order` | Replay order (0, 1, 2). |
| `step` | Position of the run in the order's matched prefix. |
| `run` | Evaluation run id. |
| `reference` | Reference defect id. |
| `tier` | `natural`, `plant_scanner`, or `plant_runfiles`. |
| `occurrence` | `first` or `repeat`, from the annotation and trial lists only. |
| `hit_ours2` | 1 if the strict ours2 score credits the reference at this step. |
| `hit_b1` | 1 if the strict B1 score credits it on this run. |
| `pattern` | `both`, `ours2_only`, `b1_only`, or `neither`. |
| `unit` | `run|reference`, the review unit shared across orders. |
| `development_case` | 1 if the unit was examined while developing the scorer. Excluded from sampling. |

### `frames/records.tsv`

This is the full frame: one row per strict detection with current-run evidence.

| Column | Meaning |
|---|---|
| `arm` | `ours2` or `b1`. |
| `order` | Replay order (B1: the order the run was paired in). |
| `step` | Position of the run in the order's matched prefix. |
| `run` | Evaluation run id. |
| `record` | Record id in the arm's step output. |
| `record_class` | The record's own class field (observable before review). |
| `status` | `credited` or `unmatched` under the strict scorer. |
| `reference` | Credited reference id, or empty. Not used for sampling. |
| `current_trials` | Count of current-run trials supporting the record. |
| `development_case` | 1 if examined while developing the scorer. |

Record samples are stratified by `arm` × `status` × `record_class` only.

### `frames/samples_opportunities.tsv` and `frames/samples_records.tsv`

Each sample file has the frame columns plus:

| Column | Meaning |
|---|---|
| `stratum` | The stratum label the row was drawn from. |
| `frame_n` | Units in the stratum frame. |
| `sample_n` | Units drawn from the stratum. |
| `weight` | `frame_n / sample_n`. |
| `cluster` | The cluster unit for intervals: `run|reference` for opportunities, `run` for records. |
| `seed` | Seed of the draw. |
| `evidence_sheet` | Opportunities only: the hashed id of the shared evidence sheet. |
| `candidate_sheets` | Opportunities only: the hashed ids of the two candidate sheets, one per arm. |
| `record_sheet` | Records only: the hashed id of the record sheet. |

## Part A review sheets

Every sheet shows only what a blinded reviewer needs. Arm names, histories, scores and other orders are never shown.

### `review/evidence/<sheet>.md`: one per sampled (run, reference)

- the run id and its commit;
- the reference text;
- excerpts of the run's trial files with trial id and step;
- on request, benchmark source excerpts at the run's commit, marked as source.

### `review/candidates/<sheet>.md`: one per sampled (order, run, reference, arm)

- the run id and the reference text;
- the anonymized records of one arm at that order's step that carry current-run evidence on the run, with hashed record ids;
- for each candidate–reference pair the strict scorer judged, the record text and the reference text, shown as an anonymized pair.

Sheets from different arms and orders are shuffled together under hashed ids.

### `review/records/<sheet>.md`: one per sampled record

- the record text and its current-run trial names;
- the reference defects whose trials overlap it, under anonymous codes; which one the scorer credited is not shown.

On candidate and record sheets, every record also lists up to 3 of its current-run cited trials, chosen by seeded draw, as `evidence_files/<anonymous trial>/` folders with complete files. This added in `reviewer-v3` after calibration showed that candidates could not be judged without the source files. The folder ids match those of the evidence sheets, and the map from trial to folder is private (`private/record_evidence_map.tsv`).

### `review/labels_evidence.tsv`

| Column | Values |
|---|---|
| `sheet`, `reviewer` | Ids. |
| `evidence` | `trial`, `source_only`, `absent` (only after the whole listed scope was read), `insufficient`. |
| `evidence_quote` | Trial code, file and a short quote (`trial`), or path and line (`source_only`). |
| `scope_reviewed` | `all` when every listed file was read in full, else what was read. |
| `note` | Free text. |

### `review/labels_candidates.tsv`

| Column | Values |
|---|---|
| `sheet`, `reviewer` | Ids. |
| `claimed_current` | `yes`, `no`, `insufficient`: a record's text claims the defect and cites a current-run trial. |
| `verified_current` | `yes`, `no`, `insufficient`: a listed evidence folder shows the specific anomaly. |
| `candidate_record` | Record code, required when either is `yes`. |
| `evidence_quote` | Folder code, file and excerpt, required when `verified_current` is `yes`. |
| `note` | Free text. |

### `review/labels_pairs.tsv`: one row per anonymized pair

The examiner judges each pair independently; the judge's verdict is not shown and is compared after unblinding.

| Column | Values |
|---|---|
| `sheet`, `pair`, `reviewer` | Ids. |
| `same_defect` | `yes`, `no`, `insufficient`. |
| `note` | Free text. |

### `review/labels_records.tsv`

| Column | Values |
|---|---|
| `sheet`, `reviewer` | Ids. |
| `real_defect` | `yes`, `no`, `insufficient`. |
| `claimed_current` | `yes`, `no`: the record cites a current-run trial for its claim. |
| `verified_current` | `yes` (with folder, file, excerpt), `no`, `insufficient`. |
| `describes_references` | Codes of the listed references the record describes, or `none`. Credit correctness is computed from this after unblinding. |
| `duplicate_of` | Code of a record it repeats, or empty. |

`unmatched_kind` (`error`, `real_outside_reference`, `duplicate_valid`) is derived after unblinding from these labels, not asked of the examiner.
| `reference_tier` | Tier assigned after review: from the credited reference, or from the reviewer's reading for unmatched records (`natural`, `plant_scanner`, `plant_runfiles`, `outside`, `insufficient`). |
| `note` | Free text. |

### `review/unblinding.tsv`

This file maps each candidate and record sheet, and each anonymized pair, to its arm, order and original ids. It is written at sample time, kept apart from reviewers, and opened only after all labels are final.

## Part B

### `synthetic/instances.tsv`

| Column | Meaning |
|---|---|
| `instance` | Synthetic defect id, e.g. `D2-03`. |
| `type` | `D1`, `D2`, or `D3`. |
| `field` | The run file and field that are changed. |
| `trials` | Trials whose records are affected. |
| `runs` | The three carrying runs (of 12) that hold the instance in this batch. |
| `batch` | The independent batch id (the pilot is one batch). |
| `params` | JSON of the generated parameters. |

### `synthetic/config.json`

- Model alias.
- Pipeline settings.
- Verify max turns and tool-call budget.
- Judge model and prompt hash.
- Run sequence and the three orders.
- Commits of the generator, replay, and scorer.
