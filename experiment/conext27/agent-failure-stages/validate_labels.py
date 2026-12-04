"""Estimate separate S2 precision and recall from completed author labels."""

import json
from collections import Counter
from pathlib import Path

import nika

nika.__path__.append("nika/src/nika")
from nika.audit.trace import parse_messages
from run_static import read_csv


def validate_citations(label, packet_path):
    state = label["author_s2"]
    if state not in {"yes", "no", "unclear", "unknowable"}:
        raise ValueError(f'Invalid label for {label["item_id"]}')
    if state == "unknowable" and not label["author_reason"].strip():
        raise ValueError(f'Missing archive-loss reason for {label["item_id"]}')
    refs = {int(i) for i in label["author_evidence_rows"].split(",") if i.strip()}
    if state == "yes" and not refs:
        raise ValueError(f'Missing witness rows for {label["item_id"]}')
    if refs:
        packet = json.loads(packet_path.read_text())
        steps, bad_lines = parse_messages(Path(packet["trace_path"]))
        available = {s.line for s in steps if s.phase == "diagnosis" and s.kind == "tool_result"}
        if bad_lines or not refs <= available:
            raise ValueError(f'Invalid output reference for {label["item_id"]}')


def fraction(a, b):
    return round(a / b, 6) if b else None


def layer_metrics(layer, directory):
    frames = [layer, "model_unclear"] if layer == "model" and (directory / "model_unclear_labels.csv").exists() else [layer]
    sample = [r for frame in frames for r in read_csv(directory / f"{frame}_labels.csv")]
    key = {r["item_id"]: r for frame in frames
           for r in read_csv(Path("model_run") / f"{frame}_labeling_key.csv")}
    assert {r["item_id"] for r in sample} == key.keys()
    weights = Counter()
    counts = Counter()
    for label in sample:
        if not label["author_s2"]:
            continue
        validate_citations(label, directory / label["packet"])
        row = key[label["item_id"]]
        k = (row["predicted_s2"], label["author_s2"])
        weights[k] += 1 / float(row["inclusion_probability"])
        counts[k] += 1
    finished = sum(counts.values())
    summary = {"reviewed": finished, "sample_size": len(sample)}
    if layer == "model" and "model_unclear" in frames:
        summary["frame_note"] = "Combines decisive and unclear samples using inclusion weights. The one failed call is outside the labeling frame."
    if finished != len(sample):
        return summary | {"status": "awaiting_author_labels"}
    tp, fp = weights["yes", "yes"], weights["yes", "no"]
    actual_yes = sum(v for (_, human), v in weights.items() if human == "yes")
    decisive_actual_yes = tp + weights["no", "yes"]
    return summary | {
        "status": "complete",
        "weighted_precision": fraction(tp, tp + fp),
        "weighted_recall": fraction(tp, actual_yes),
        "weighted_recall_on_decisive_predictions": fraction(tp, decisive_actual_yes),
        "author_unknowable": sum(n for (_, human), n in counts.items() if human == "unknowable"),
        "sample_counts": {f"{pred}/{human}": n for (pred, human), n in sorted(counts.items())},
        "weighted_counts": {f"{pred}/{human}": n for (pred, human), n in sorted(weights.items())},
    }


def main():
    directory = Path("labeling")
    output = {
        layer: layer_metrics(layer, directory)
        for layer in ("static", "model")
        if (directory / f"{layer}_labels.csv").exists()
    }
    Path("author_validation.json").write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
