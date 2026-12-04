"""Estimate evidence recovery in a stratified sample of original S2 negatives."""

from collections import Counter
import json
from pathlib import Path

from run_static import read_csv, write_csv
from summarize_opus import wilson

OUT = Path("opus_validation/window_review")
DECISIVE = {"yes", "no"}
UNRESOLVED = {"unclear", "failure", "unknowable"}
LAYERS = {"static": 152, "model": 373}


def packet_rows(mode, item):
    packet = json.loads((OUT / mode / "input" / f"{item}.json").read_text())
    return {observation["row"]: (call["call_row"], observation)
            for call in packet["tool_window"] for observation in call["outputs"]}


def inspect_citations(row):
    row.update(missing_wide_rows="[]", excerpted_wide_rows="[]", unflagged_missing_calls="[]",
               automatic_attribution="")
    if row["wide_s2"] != "yes":
        return row
    item = row["item_id"]
    wide = packet_rows(row.get("wide_variant", "wide"), item)
    narrow = packet_rows("narrow", item)
    cited = json.loads(row["wide_rows"])
    assert cited and set(cited) <= wide.keys(), item
    assert set(json.loads(row["narrow_rows"])) <= narrow.keys(), item
    flags = json.loads((OUT / "narrow" / "input" / f"{item}.json").read_text())[
        "potentially_relevant_calls_outside_window"]
    missing = sorted(n for n in cited if n not in narrow)
    excerpted = sorted(n for n in cited if n in narrow and narrow[n][1].get("excerpted_for_packet")
                       and narrow[n][1]["text"] != wide[n][1]["text"])
    if row["narrow_s2"] == "yes":
        reason = "witness_also_detected_in_narrow"
    elif row["narrow_s2"] in {"no", "unclear"} and (missing or excerpted):
        reason = "candidate_omission"
    elif row["narrow_s2"] in {"no", "unclear"}:
        reason = "verdict_changed_shared_cited_rows"
    else:
        reason = "narrow_call_unresolved"
    return row | {"missing_wide_rows": json.dumps(missing), "excerpted_wide_rows": json.dumps(excerpted),
                  "unflagged_missing_calls": json.dumps(sorted({wide[n][0] for n in missing} - set(flags))),
                  "automatic_attribution": reason}


def estimates(rows):
    weighted = [(r["item_id"], float(r["weight"])) for r in rows]

    def estimate(predicate):
        return {"sample_events": sum(predicate(r) for r in rows),
                **wilson(sum(float(r["weight"]) for r in rows if predicate(r)), weighted)}

    return {
        "sample": len(rows), "population": round(sum(weight for _, weight in weighted)),
        "wide_outcomes": dict(Counter(r["wide_s2"] for r in rows)),
        "narrow_outcomes_given_wide_yes": dict(Counter(r["narrow_s2"] for r in rows if r["wide_s2"] == "yes")),
        "full_view_recovery": estimate(lambda r: r["wide_s2"] == "yes"),
        "full_view_recovery_if_all_unresolved_were_yes": estimate(
            lambda r: r["wide_s2"] == "yes" or r["wide_s2"] in UNRESOLVED),
        "paired_recovery_candidates": estimate(lambda r: r["automatic_attribution"] == "candidate_omission"),
        "confirmed_window_recovery": estimate(lambda r: r["reviewed_attribution"] == "omission"),
    }


def main():
    sample = read_csv(OUT / "sample.csv")
    results = read_csv(OUT / "result_index.csv")
    extensions = {r["item_id"]: r for r in read_csv(OUT / "extended_index.csv")}
    assert len(extensions) == 3, "All three diagnostic cutoff corrections must finish"
    assert len(sample) == len(results) == len({r["item_id"] for r in results}) == 50
    rows = []
    for source, result in zip(sample, results, strict=True):
        assert all(source[key] == result[key] for key in ("item_id", "layer", "weight"))
        final = extensions.get(source["item_id"], {})
        if final:
            assert final["initial_wide_s2"] == result["wide_s2"]
            assert all(source[key] == final[key] for key in ("item_id", "layer", "weight"))
        result |= {"wide_variant": "wide"} | final
        assert result["wide_s2"] in DECISIVE | UNRESOLVED
        rows.append(inspect_citations(source | result))
    decisions = OUT / "attribution_review.csv"
    reviewed = {r["item_id"]: r for r in read_csv(decisions)} if decisions.exists() else {}
    candidates = {r["item_id"] for r in rows if r["automatic_attribution"] == "candidate_omission"}
    for row in rows:
        decision = reviewed.get(row["item_id"], {})
        row.update(reviewed_attribution=decision.get("reviewed_attribution", ""),
                   attribution_note=decision.get("attribution_note", ""))
    fields = list(dict.fromkeys(key for row in rows for key in row))
    positives = [r for r in rows if r["wide_s2"] == "yes"]
    if positives:
        write_csv(OUT / "attribution.csv", fields, positives)
    assert candidates == reviewed.keys(), f"Review candidate omissions in attribution.csv: {sorted(candidates)}"
    assert all(r["reviewed_attribution"] in {"omission", "insufficient", "present_in_narrow"} for r in reviewed.values())
    assert Counter(r["layer"] for r in rows) == {"static": 15, "model": 35}
    write_csv(OUT / "final_result_index.csv", fields, rows)
    summary = {"all": estimates(rows)}
    for layer, population in LAYERS.items():
        summary[layer] = estimates([r for r in rows if r["layer"] == layer])
        assert summary[layer]["population"] == population
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
