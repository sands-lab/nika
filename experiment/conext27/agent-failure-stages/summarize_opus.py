"""Calculate agreement and accuracy relative to the independent blind annotator."""

from collections import Counter
import json
import math
from pathlib import Path

import opus_review
from outcomes import adjudications
from evidence import identifier
from run_static import read_csv, write_csv
from trajectory import ROOT, read_calls

DIR = opus_review.DIR
LABELS = ("yes", "no", "unclear", "unknowable")
DECISIVE = {"yes", "no"}


def ratio(a, b):
    return a / b if b else None


def kappa(matrix):
    total = sum(matrix.values())
    if not total:
        return None
    levels = {v for key in matrix for v in key}
    expected = sum(
        sum(v for (x, _), v in matrix.items() if x == y)
        * sum(v for (_, x), v in matrix.items() if x == y)
        for y in levels
    ) / total**2
    observed = sum(matrix[y, y] for y in levels) / total
    return ratio(observed - expected, 1 - expected)


def wilson(success, weighted):
    weight = sum(w for _, w in weighted)
    n = ratio(weight**2, sum(w*w for _, w in weighted))
    p = ratio(success, weight)
    if p is None:
        return None
    z = 1.959963984540054
    d = 1 + z*z/n
    center = (p + z*z/(2*n))/d
    half = z*math.sqrt(p*(1-p)/n + z*z/(4*n*n))/d
    return {"point": p, "low": max(0, center-half), "high": min(1, center+half),
            "half_width": half, "effective_n": n, "sample_denominator": len(weighted)}


def evaluate(layer, rows):
    matrix, counts = Counter(), Counter()
    binary = Counter()
    for row in rows:
        a, b = row["evaluated_s2"], row["opus_s2"]
        w = row["weight"]
        counts[a, b] += 1
        if b in LABELS and b != "unknowable":
            matrix[a, b] += w
        if a in DECISIVE and b in DECISIVE:
            binary[a, b] += w
    predictive_yes = [(r["opus_s2"], r["weight"]) for r in rows
                      if r["evaluated_s2"] == "yes" and r["opus_s2"] in DECISIVE]
    reference_yes = [(r["evaluated_s2"], r["weight"]) for r in rows if r["opus_s2"] == "yes"]
    tp = matrix["yes", "yes"]
    return ({
        "layer": layer, "sample": len(rows), "annotator_decisive": sum(r["opus_s2"] in DECISIVE for r in rows),
        "precision": wilson(tp, predictive_yes), "recall": wilson(tp, reference_yes),
        "recall_on_both_decisive": ratio(tp, binary["yes", "yes"] + binary["no", "yes"]),
        "kappa_all_known": kappa(matrix), "kappa_both_decisive": kappa(binary),
    }, [
        {"layer": layer, "evaluated_s2": a, "opus_s2": b,
         "sample_count": counts[a, b], "weighted_count": f"{matrix[a,b]:.6f}" if b not in {"failure","unknowable"} else ""}
        for a in ("yes", "no", "unclear")
        for b in (*LABELS, "failure")
    ])


def percent(interval):
    if interval is None:
        return "Undefined"
    return (f'{100*interval["point"]:.1f}% [{100*interval["low"]:.1f}, {100*interval["high"]:.1f}] '
            f'(half-width {100*interval["half_width"]:.1f} pp, n_eff={interval["effective_n"]:.1f})')


def main():
    key = read_csv(DIR / "sampling_key.csv")
    original = {identifier(r): r for r in adjudications()}
    rows = []
    for r in key:
        item = r["item_id"]
        p = DIR / "jobs" / item / "result.json"
        current = json.loads(p.read_text())
        packet = json.loads((DIR / "blind_packets" / (item + ".json")).read_text())
        if current["s2"] != "failure":
            receipt = json.loads((p.parent / f'attempt-{current["attempt"]}' / "stdout.json").read_text())
            assert set(receipt["modelUsage"]) == {opus_review.MODEL}, item
            opus_review.validate({k: current[k] for k in ("s2","evidence_rows","reason")}, packet)
        trace = ROOT / "trajectories/0.2.0" / r["submission"] / "trials" / r["trial"] / "messages.jsonl"
        if current["evidence_rows"]:
            assert set(current["evidence_rows"]) <= {n for c in read_calls(trace) for n, _ in c.outputs}
        source = original[item]
        assert source["s2"] == r["s2"]
        rows.append(r | {
            "evaluated_s2": r["s2"], "weight": 1/float(r["inclusion_probability"]),
            "evaluated_evidence_rows": source["s2_evidence_rows"], "evaluated_reason": source["s2_reason"],
            "opus_s2": current["s2"], "opus_evidence_rows": json.dumps(current["evidence_rows"]),
            "opus_reason": current["reason"], "trace": str(trace),
        })
    assert len(rows) == 377
    write_csv(DIR / "annotations.csv", list(rows[0]), rows)
    label_fields = ["item_id", "opus_s2", "opus_evidence_rows", "opus_reason"]
    write_csv(DIR / "labels.csv", label_fields, [{k:r[k] for k in label_fields} for r in rows])
    disagreements = [r for r in rows if r["opus_s2"] != r["evaluated_s2"]]
    disagreements.sort(key=lambda r: (not {r["opus_s2"], r["evaluated_s2"]} <= DECISIVE, r["s2_layer"], r["fault_type"]))
    write_csv(DIR / "disagreements.csv", list(rows[0]), disagreements)
    summary, matrices = [], []
    for layer in ("static", "model"):
        metrics, matrix = evaluate(layer, [r for r in rows if r["s2_layer"] == layer])
        summary.append(metrics)
        matrices.extend(matrix)
    write_csv(DIR / "confusion.csv", list(matrices[0]), matrices)
    (DIR / "metrics.json").write_text(json.dumps(summary, indent=2) + "\n")
    overruled = Counter(r["opus_s2"] for r in rows if r["evaluated_s2"] == "unclear")
    opposites = sum({r["opus_s2"],r["evaluated_s2"]} == DECISIVE for r in disagreements)
    review_counts = Counter(r["opus_s2"] for r in rows)
    lines = [
        "# Independent S2 validation", "",
        "Claude Opus 5.5 annotated 150 statically decided cases, 150 model yes/no cases, and all 77 model unclear cases using blind evidence packets.",
        "The reference is an independent annotator from a different model family than GPT-6.1-sol. The comparisons estimate agreement with Opus.",
        "", "| Layer | Review rows | Precision (approximate 95% CI) | Recall (approximate 95% CI) | Cohen's κ | Binary κ |",
        "| --- | ---: | --- | --- | ---: | ---: |",
    ]
    for r in summary:
        lines.append(f'| {r["layer"]} | {r["sample"]} | {percent(r["precision"])} | {percent(r["recall"])} | '
                     f'{r["kappa_all_known"]:.3f} | {r["kappa_both_decisive"]:.3f} |')
    lines.extend([
        "",
        "Metrics use inverse inclusion probabilities. Precision conditions on evaluated yes and decisive Opus labels. "
        "Recall conditions on Opus yes and counts evaluated unclear as misses. "
        "Cohen's κ includes explicit unclear labels. Binary κ uses only pairs with yes/no from both methods. "
        "Annotator unknowable and failed calls remain visible in the raw confusion counts. The one original GPT execution failure was outside the review frame.",
        "",
        "| Reviewed slice | Opus yes | Opus no | Opus unclear | Opus unknowable | Opus failure |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        "| All 377 annotations | " + " | ".join(str(review_counts[v]) for v in (*LABELS, "failure")) + " |",
        "| All 77 GPT unclear | " + " | ".join(str(overruled[v]) for v in (*LABELS, "failure")) + " |",
        "",
        "The approximate 95% intervals use Wilson bounds and the Kish effective sample size for each weighted denominator. "
        "These bounds treat sampled rows as independent. The realized number of decisive positives and the weights affect the interval half-width.",
        "",
        f"The disagreement list contains {len(disagreements)} rows. The {opposites} opposite yes/no decisions appear first. "
        "It includes the original and Opus reasons, cited rows, and source paths.",
        "",
        "Raw and weighted confusion counts appear in `opus_validation/confusion.csv`. "
        "The annotations leave the original stage results intact.",
    ])
    timeout = next((r for r in rows if r["item_id"] == "5db9e534ff646bf22ee9"), None)
    if timeout and timeout["opus_s2"] == "unknowable":
        lines.extend([
            "",
            "For the one Opus `unknowable` verdict, the raw transcript shows the missing packet output was an agent-visible "
            "tool timeout. This reference label remains in the raw confusion table. The underlying trace supplies no "
            f"archive-only exclusion for that call. [Raw tool result]({timeout['trace']}:43)",
        ])
    (DIR / "validation.md").write_text("\n".join(lines) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
