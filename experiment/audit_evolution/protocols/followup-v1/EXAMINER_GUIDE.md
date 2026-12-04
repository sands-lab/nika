# Reviewer guide: blind review of audit outputs

This guide defines a labelling task. Each sheet asks a few questions about a defect in an evaluation benchmark for network-troubleshooting agents, or about a record an audit wrote. Answer each question only from the material on the sheet and the files it lists in this folder. Do not read or search anything outside this folder.

## Background

The benchmark gives an agent a broken (or healthy) network and asks it to find the fault. A **trial** is one such attempt; a **run** is one agent's set of trials. A trial's files record what the agent did (`messages.jsonl`), how the trial was set up (`run.json`, `nika.jsonl`), the true fault (`ground_truth.json`), the agent's answer (`submission.json`), and its scores (`eval_metrics.json`).

A **defect** is a flaw in a task, a tool, or a trial's execution that makes a trial's score misstate the agent's ability. Mistakes of the diagnosing agent itself are not defects.

There are three kinds of sheets. Every id on a sheet is an anonymous code. Sheets do not say which audit produced a record, in what order runs were audited, or how anything was scored. Do not try to infer this.

## Evidence sheets

An evidence sheet names a run and a **reference defect**, and lists up to three trials of that run with their files under `evidence_files/<trial code>/`.

The reference text is a claim to check, not evidence. Read the listed files and decide whether the trial files themselves show the defect.

| Label | Use when |
|---|---|
| `trial` | A listed file shows the defect. Quote it: trial code, file, and a short excerpt. |
| `source_only` | The trial files do not show it, but the benchmark source at the trial's commit does. Give the path and line. Use this only if the source is provided with the sheet; otherwise use `insufficient`. |
| `absent` | Every listed file was read in full and none shows the defect. Set `scope_reviewed` to `all`. |
| `insufficient` | The listed material does not let you decide: a needed file is not listed, or the material is ambiguous. Say why in `note`. |

Do not use the reference text, a signature, or any score as evidence. Quote only what the files contain.

## Two kinds of support

Keep these apart in every judgment about a record:

- **Claimed:** the record's own text states the defect and names a trial of this run. A summary that cites a trial id is a claim, not evidence.
- **Verified:** you opened that trial's files under `evidence_files/` and found the specific anomaly there. Quote it: the folder code, the file, and a short excerpt.

If the files needed to verify a claim are not listed, or you cannot find the anomaly in them, the verified answer is `insufficient` (or `no` if the files show the opposite). Do not answer `yes` to a verified question from the record text alone.

## Candidate sheets

A candidate sheet names a run and a reference defect, and lists the records one audit wrote for that run. Each record shows the trials it cites and the `evidence_files/` folders for up to three of them.

- **`claimed_current`**: does any listed record claim this reference defect and cite a trial of this run? Answer `yes` (give the record code), `no`, or `insufficient`.
- **`verified_current`**: for a record that claims it, does a listed evidence folder show the specific anomaly? Answer `yes` with the record code and a quote (folder, file, excerpt), `no`, or `insufficient`.
- **`same_defect`**, one row per listed pair: does the record describe the same defect as the reference, meaning the same mechanism in the same component? Answer `yes`, `no`, or `insufficient`. This is about what the record says. A record that shares a symptom, a tool, or a class with the reference, but names a different mechanism, is a different defect.

Judge each pair on its own. The sheet does not show any earlier decision on the pair.

## Record sheets

A record sheet shows one record, the trials it cites with evidence folders for up to three of them, and the reference defects whose trials overlap it.

| Label | Question |
|---|---|
| `real_defect` | Is the record a real defect, as defined above? `yes`, `no`, `insufficient`. |
| `claimed_current` | Does the record cite a trial of this run for its claim? `yes`, `no`. |
| `verified_current` | Does a listed evidence folder show the specific anomaly? `yes` with folder, file and excerpt, `no`, or `insufficient`. |
| `describes_references` | Which listed reference codes does it describe? Give the codes, or `none`. |
| `duplicate_of` | Does it repeat another record on the same sheet? Give the code, or leave empty. |

## Output

- Write one row per sheet (or per pair) into the matching table under `labels/`, with your reviewer id in the `reviewer` column. Do not edit sheets or evidence files.
- Use `insufficient` whenever the material does not decide the question. It is counted separately, never as `no`.
- Give a short reason in `note` for every `no`, `absent`, or `insufficient`.
- Label each sheet on its own. Do not compare sheets or keep a tally across them.
