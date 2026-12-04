"""Compute frozen-reference scores and offline scan retention through K=10."""

import csv
import json
import sys
from collections import Counter, defaultdict
from itertools import combinations, product
from pathlib import Path
from statistics import mean

sys.dont_write_bytecode = True

ROOT = Path("audit-archive")
OUT = Path(__file__).resolve().parent
INPUTS = ROOT / "refexp/final/inputs"
FINAL = ROOT / "refexp/final_v2"
ARMS = {
    "gpt": ROOT / "model2/gpt61",
    "qthink": ROOT / "model2/qwen-rerun/think",
}
STRATA = ("all", "trajectory_evidence", "aggregate_only")
LABELS = {"gpt": "GPT-6.1-sol", "qthink": "Q-think", "union": "Union"}
K_MAX = 10


def read(path):
    return json.loads(path.read_text())


def group_samples(root, steps, start=0):
    # Load each historical grouping implementation in its own Python process.
    sys.path.insert(0, str(root / "src/.agents/skills/nika-submission-audit/scripts"))
    from auditlib.aggregate import Group, group_findings

    summarize = Group.summary

    def include_lineage(group, trials, n_samples):
        return summarize(group, trials, n_samples) | {
            "sample_ids": sorted({sample for _, sample in group.samples}),
            "all_refs": [list(ref) for ref in sorted(set(group.refs))],
        }

    Group.summary = include_lineage
    lineage = {}
    sample_cost = Counter()
    written = {card for step in steps[:start] for card in step["written"]}
    for index, step in enumerate(steps[start:], start):
        submission = step["submission"]
        scan = root / "prepared" / submission / "scan.jsonl"
        records = {}
        for line in scan.read_text().splitlines():
            record = json.loads(line)
            key = (record["trial"], record["sample"])
            records[key] = record
            sample_cost[record["sample"]] += record["requests"]
        assert len(records) == 765
        assert Counter(sample for _, sample in records) == {0: 255, 1: 255, 2: 255}
        assert all(not record["errors"] for record in records.values())
        grouped = group_findings(list(records.values()), {})
        historical = read(root / "replay" / f"{index:02d}_{submission}" / "work/groups.json")
        assert len(grouped) == len(historical), (submission, len(grouped), len(historical))
        for reproduced, saved in zip(grouped, historical, strict=True):
            assert reproduced["claim"] == saved.get("original_claim", saved["claim"]), submission
            for key in ("class", "all_refs", "sample_agreement"):
                assert reproduced[key] == saved[key], (submission, key)
            card = saved.get("curation", {}).get("written")
            if card:
                assert card in step["written"]
                if card not in written:
                    assert card not in lineage
                    lineage[card] = reproduced["sample_ids"]
        written.update(step["written"])
    return {"lineage": lineage, "sample_requests": sample_cost}


def detector_stratum(kinds):
    if set(kinds) <= {"metric", "validity"}:
        return "aggregate_only"
    return "trajectory_evidence"


def discovery(steps, mapping, kinds, presence, budget, keep=None):
    seen_refs = set()
    learned = set()
    by_stratum = {stratum: set() for stratum in STRATA}
    for step in steps[:budget]:
        seen_refs.update(presence[step["submission"]])
        for card in set(step["written"]) - learned:
            if card in mapping and (keep is None or card in keep):
                refs = mapping[card]
                by_stratum["all"].update(refs)
                by_stratum[detector_stratum(kinds[card])].update(refs)
        learned.update(step["written"])
    return {stratum: refs & seen_refs for stratum, refs in by_stratum.items()}, seen_refs


def recognition(raw, targets, mapping, kinds, presence):
    pairs = {stratum: set() for stratum in STRATA}
    for submission in targets:
        for card, trials in raw["subs"][submission]["known"].items():
            if card not in mapping:
                continue
            label = detector_stratum(kinds[card])
            if label == "aggregate_only" and not trials:
                continue
            attributed = {(submission, ref) for ref in set(mapping.get(card, []))
                          & presence[submission]}
            pairs[label].update(attributed)
            pairs["all"].update(attributed)
    return pairs


def precision_proxy(population, statistics, keep):
    size = 0
    supported = 0.0
    optimistic = 0.0
    for row in statistics["strata"]:
        fires = population[row["detector_kind"]]
        count = sum(fire["card"] in keep for fire in fires)
        size += count
        supported += count * row["strict"]
        optimistic += count * row["optimistic"]
    return size, supported / size, optimistic / size


def precision_at_budget(frame, strata, keep):
    counts = Counter(row["detector_kind"] for row in frame if row["card"] in keep)
    total = sum(counts.values())
    return {"precision_population": total} | {
        f"precision_{field}": sum(n * float(strata[kind][field])
                                  for kind, n in counts.items()) / total
        for field in ("strict_low", "strict_high", "optimistic_low", "optimistic_high")
    }


def union(arm_values):
    return {stratum: set.union(*(v[stratum] for v in arm_values))
            for stratum in STRATA}


def plot(rows):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    figure, axes = plt.subplots(1, 3, figsize=(13, 4.3), layout="constrained")
    labels = ["Historical scan evidence\nretained at K=10", "Chronological discovery",
              "Model overlap at K=10"]
    colors = {"gpt": "#315b7d", "qthink": "#bf5e31", "union": "#367251"}
    for arm in LABELS:
        scans = [r for r in rows if r.get("analysis") == "scan_summary"
                 and r["arm"] == arm]
        axes[0].errorbar(
            [r["scans_per_trial"] for r in scans],
            [r["count_mean"] for r in scans],
            yerr=[[r["count_mean"] - r["count_min"] for r in scans],
                  [r["count_max"] - r["count_mean"] for r in scans]],
            marker="o", capsize=3, color=colors[arm], label=LABELS[arm],
        )
        prefixes = [r for r in rows if r["analysis"] == "discovery"
                    and r["arm"] == arm and r["stratum"] == "all"
                    and r["reference_class"] == "all"]
        axes[1].plot([r["K"] for r in prefixes], [r["count"] for r in prefixes],
                     marker="o", color=colors[arm])
        axes[2].bar(LABELS[arm], prefixes[-1]["count"], color=colors[arm])
        axes[2].text(LABELS[arm], prefixes[-1]["count"] + 1, str(prefixes[-1]["count"]),
                     ha="center")
    axes[0].legend(frameon=False)
    axes[0].set(xlabel="Selected scans per trial", xticks=[1, 2, 3],
                ylabel="Distinct frozen defects (reviewed lower bound)")
    axes[1].set(xlabel="Audited submissions (K)", xticks=range(K_MAX + 1))
    for ax, title in zip(axes, labels, strict=True):
        ax.set_title(title)
        ax.set_ylim(0, max(90, max(r["count"] for r in rows
                                  if r["analysis"] == "model_overlap") + 12,
                           max(r["count_max"] for r in rows
                               if r["analysis"] == "scan_summary") + 12))
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", alpha=0.2)
        ax.set_axisbelow(True)
    figure.savefig(OUT / "scaling.png", dpi=180)


def main():
    arm_data = {}
    names = [entry["submission"] for entry in read(INPUTS / "qwen_replay.json")]
    assert len(names) == len(set(names)) == 21
    references = {r["id"]: r["class"] for r in read(INPUTS / "references.json")}
    id_presence = read(INPUTS / "presence.json")
    assert len(references) == len(id_presence) == 116
    presence = {s: {ref for ref, submissions in id_presence.items() if s in submissions}
                for s in names}
    holdout = names[10:]
    holdout_pairs = sum(len(presence[s]) for s in holdout)

    from score_wp6_progress import reviewed_mapping

    firing_frame = read(OUT / "offline/precision-k10-frame.json")
    with (OUT / "offline/precision-k10-strata.csv").open() as handle:
        precision_strata = list(csv.DictReader(handle))

    for arm, root in ARMS.items():
        steps = read(INPUTS / f"{arm}_replay.json")
        assert [step["submission"] for step in steps] == names[:5]
        assert [step["written"] for step in steps] == [
            step["written"] for step in read(root / "replay/replay.json")]
        evidence = read(OUT / f".{arm}_scan_lineage.json")
        extension = read(OUT / f"offline/{arm}-scan-lineage.json")
        all_steps = read(OUT / "pilot" / arm / "replay/replay.json")
        assert [step["submission"] for step in all_steps] == names[:K_MAX]
        assert [step["written"] for step in all_steps[:5]] == [step["written"] for step in steps]
        mapping, kinds = reviewed_mapping(arm, references, presence)[1:]
        precision = FINAL / "precision/both" / arm
        arm_data[arm] = dict(
            steps=all_steps, lineage=evidence["lineage"] | extension["lineage"],
            requests=Counter(evidence["sample_requests"]) + Counter(extension["sample_requests"]),
            mapping=mapping, kinds=kinds,
            population=read(precision / "population.json"),
            statistics=read(precision / "statistics.json"),
            extension_frame=[row for row in firing_frame if row["arm"] == arm],
            extension_strata={row["detector_kind"]: row for row in precision_strata if row["arm"] == arm},
        )

    rows = []
    for k in range(K_MAX + 1):
        discoveries = {}
        heldout_pairs = {}
        for arm, data in arm_data.items():
            root = ARMS[arm] if k <= 5 else OUT / "offline" / arm
            raw = read(root / "results/raw" / f"K{k:02d}.json")
            assert raw["K"] == k and list(raw["subs"]) == names
            discoveries[arm], exposed = discovery(
                data["steps"], data["mapping"], data["kinds"], presence, k,
            )
            heldout_pairs[arm] = recognition(
                raw, holdout, data["mapping"], data["kinds"], presence,
            )
            if k == 5:
                old_pairs = recognition(raw, names[k:], data["mapping"], data["kinds"],
                                        presence)
                assert sum(len(presence[s]) for s in names[k:]) == 1443
                assert len(old_pairs["all"]) == {"gpt": 364, "qthink": 466}[arm]
                assert len(old_pairs["trajectory_evidence"]) == {"gpt": 364, "qthink": 384}[arm]
        discoveries["union"] = union(discoveries.values())
        heldout_pairs["union"] = union(heldout_pairs.values())
        if k == 5:
            assert len(exposed) == 106
            assert {arm: len(found["all"]) for arm, found in discoveries.items()} == {
                "gpt": 62, "qthink": 66, "union": 81,
            }
        rows.append(dict(analysis="model_overlap", K=k, arm="intersection",
                         count=len(discoveries["gpt"]["all"] & discoveries["qthink"]["all"])))
        for arm in LABELS:
            for stratum in STRATA:
                for cls in ("all", *sorted(set(references.values()))):
                    den = sum(cls == "all" or references[r] == cls for r in exposed)
                    count = sum(cls == "all" or references[r] == cls
                                for r in discoveries[arm][stratum])
                    rows.append(dict(analysis="discovery", arm=arm, K=k, stratum=stratum,
                                     reference_class=cls, count=count, denominator=den,
                                     fraction=count / den if den else None))
                count = len(heldout_pairs[arm][stratum])
                rows.append(dict(analysis="fixed_holdout_recognition", arm=arm, K=k,
                                 stratum=stratum, count=count, denominator=holdout_pairs,
                                 fraction=count / holdout_pairs))

    measurements = defaultdict(list)
    for n in (1, 2, 3):
        subsets = list(combinations(range(3), n))
        results = {}
        for subset in subsets:
            for arm, data in arm_data.items():
                lineage = data["lineage"]
                keep = {card for step in data["steps"] for card in step["written"]
                        if card not in lineage or set(lineage[card]).intersection(subset)}
                found, _ = discovery(data["steps"], data["mapping"], data["kinds"],
                                     presence, K_MAX, keep)
                results[arm, subset] = found
                size, strict, optimistic = precision_proxy(
                    data["population"], data["statistics"], keep,
                )
                if n == 3:
                    assert size == data["statistics"]["population"]
                    assert abs(strict - data["statistics"]["weighted_supported_fraction"]) < 1e-12
                row = dict(analysis="scan_combination", arm=arm, K=K_MAX, scans_per_trial=n,
                           sample_ids="+".join(map(str, subset)), count=len(found["all"]),
                           historical_precision_population=size, historical_precision_proxy=strict,
                           historical_precision_proxy_optimistic=optimistic,
                           scan_requests=sum(data["requests"][str(i)] for i in subset),
                           **precision_at_budget(data["extension_frame"], data["extension_strata"], keep))
                rows.append(row)
                measurements[arm, n].append(row)
        for gpt_subset, qthink_subset in product(subsets, repeat=2):
            found_union = union([results["gpt", gpt_subset], results["qthink", qthink_subset]])
            gpt_ids = "+".join(map(str, gpt_subset))
            qthink_ids = "+".join(map(str, qthink_subset))
            row = dict(analysis="scan_combination", arm="union", K=K_MAX, scans_per_trial=n,
                       sample_ids=f"gpt={gpt_ids}|qthink={qthink_ids}", count=len(found_union["all"]))
            rows.append(row)
            measurements["union", n].append(row)

    for (arm, n), group in measurements.items():
        row = dict(analysis="scan_summary", arm=arm, K=K_MAX, scans_per_trial=n,
                   combinations=len(group))
        for metric in ("count", "precision_strict_low", "precision_strict_high",
                       "precision_optimistic_low", "precision_optimistic_high",
                       "historical_precision_proxy", "historical_precision_proxy_optimistic"):
            if metric in group[0]:
                values = [r[metric] for r in group]
                row.update({f"{metric}_mean": mean(values), f"{metric}_min": min(values),
                            f"{metric}_max": max(values)})
        rows.append(row)

    columns = list(dict.fromkeys(key for row in rows for key in row))
    columns.append("mapping")
    with (OUT / "scaling.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(row | {"mapping": "reviewed_lower_bound"} for row in rows)
    plot(rows)
    print(f"Fixed holdout contains {len(holdout)} submissions and {holdout_pairs} reference pairs.")
    for row in rows:
        if row["analysis"] == "scan_summary":
            print({key: row[key] for key in ("arm", "scans_per_trial", "count_mean", "count_min", "count_max")})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2] == "extension":
        arm = sys.argv[1]
        run = OUT / "pilot" / arm
        evidence = group_samples(run, read(run / "replay/replay.json"), start=5)
        (OUT / f"offline/{arm}-scan-lineage.json").write_text(json.dumps(evidence, indent=2) + "\n")
    elif len(sys.argv) == 2:
        arm = sys.argv[1]
        evidence = group_samples(ARMS[arm], read(INPUTS / f"{arm}_replay.json"))
        (OUT / f".{arm}_scan_lineage.json").write_text(json.dumps(evidence, indent=2) + "\n")
    else:
        main()
