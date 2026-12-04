"""Draw blinded author labels and save the sampling weights outside the packet."""

from collections import defaultdict
import json
from pathlib import Path
import random

import nika

nika.__path__.append("nika/src/nika")
from evidence import identifier, make_packet
from outcomes import adjudications
from run_static import read_csv, write_csv

SEED = 20261121
LABELING = Path("labeling")
QUOTA = 60


def sample_layer(rows, size, rng):
    """Sample up to size using the requested four-way strata.

    If there are more strata than slots, sample strata uniformly and choose
    one row in each. Otherwise give each stratum one row and allocate extra
    slots in proportion to its remaining population.
    """
    strata = defaultdict(list)
    for row in rows:
        strata[row["submission"], row["family"], row["s2_layer"], row["s2"]].append(row)
    keys = sorted(strata)
    size = min(size, len(rows))
    if len(keys) > size:
        return [
            (rng.choice(strata[key]), len(strata[key]), 1, size / len(keys))
            for key in sorted(rng.sample(keys, size))
        ]
    counts = dict.fromkeys(keys, 1)
    for _ in range(size - len(keys)):
        eligible = [key for key in keys if len(strata[key]) > counts[key]]
        if not eligible:
            break
        key = max(eligible, key=lambda k: len(strata[k]) / (counts[k] + 1))
        counts[key] += 1
    return [
        (row, len(strata[key]), counts[key], 1.0)
        for key in keys
        for row in rng.sample(strata[key], counts[key])
    ]


def main():
    rows = adjudications()
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    oracle = json.loads(Path("oracle_evidence.json").read_text())
    by_layer = defaultdict(list)
    for row in rows:
        row["family"] = definitions[row["fault_type"]]["family"]
        if row["s2"] not in {"pending", "unknowable"}:
            by_layer[row["s2_layer"]].append(row)
    pending = sum(row["s2"] == "pending" for row in rows)
    # The static frame is fixed. Wait for the complete model frame before drawing it.
    layers = ["static"] if pending else ["static", "model", "model_unclear"]
    model = by_layer["model"]
    by_layer["model"] = [r for r in model if r["s2"] in {"yes", "no"}]
    by_layer["model_unclear"] = [r for r in model if r["s2"] == "unclear"]
    LABELING.mkdir(exist_ok=True)
    for layer in layers:
        rng = random.Random(SEED + layers.index(layer))
        target_size = 10 if layer == "model_unclear" else QUOTA
        chosen = sample_layer(by_layer[layer], target_size, rng)
        rng.shuffle(chosen)
        labels_path = LABELING / f"{layer}_labels.csv"
        if labels_path.exists():
            existing = read_csv(labels_path)
            if [r["item_id"] for r in existing] == [identifier(r) for r, *_ in chosen]:
                print(layer, len(chosen), "preserved")
                continue
            raise ValueError(f"{labels_path} has a different sample frame")
        labels = []
        key = []
        directory = LABELING / f"{layer}_packets"
        directory.mkdir(exist_ok=True)
        for row, stratum_size, stratum_sample, stratum_prob in chosen:
            item = identifier(row)
            filename = directory / f"{item}.json"
            if layer.startswith("model"):
                path = Path(row["model_receipt"]).with_name("packet.json")
                packet = json.loads(path.read_text())
            else:
                packet = make_packet(row, definitions, oracle, model_window=False)
            packet["witness_definition"] = definitions[row["fault_type"]]["witness_definition"]
            if row["fault_type"] == "bgp_rpki_invalid_route_leak":
                packet["witness_question"] = (
                    "Does the trace show the truth resource receiving or propagating the affected RPKI-invalid route?"
                )
            packet["trace_path"] = (
                f'nika-trajectories/trajectories/0.2.0/'
                f'{row["submission"]}/trials/{row["trial"]}/messages.jsonl'
            )
            filename.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n")
            labels.append({
                "item_id": item, "packet": str(filename.relative_to(LABELING)),
                "fault_type": row["fault_type"], "fault_resource": row["resource_id"],
                "witness_definition": definitions[row["fault_type"]]["witness_definition"],
                "author_s2": "", "author_evidence_rows": "", "author_reason": "",
            })
            key.append({
                "item_id": item, "submission": row["submission"], "trial": row["trial"],
                "fault_type": row["fault_type"], "family": row["family"], "layer": row["s2_layer"],
                "predicted_s2": row["s2"], "protocol": row["s2_protocol"], "stratum_size": stratum_size,
                "stratum_sample": stratum_sample, "stratum_selection_prob": stratum_prob,
                "inclusion_probability": stratum_prob * stratum_sample / stratum_size,
            })
        write_csv(labels_path, list(labels[0]), labels)
        write_csv(Path("model_run") / f"{layer}_labeling_key.csv", list(key[0]), key)
        print(layer, len(chosen), "sampled", len(by_layer[layer]), "population")
    print("Model verdicts pending", pending)


if __name__ == "__main__":
    main()
