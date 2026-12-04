"""Join independently reviewed mappings with archived matcher output."""

from collections import Counter
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT / ".work"
STREAMS = ("codex", "qwen", "opus")
PROBES = {
    "SIG-K8S-PINGMESH-CLIENT-ONLY": "run_pingmesh_snapshot",
    "HARNESS-K3S-NODES-NO-CAPTURE-TOOL": "packet_capture_start",
}


def read(path):
    return json.loads(path.read_text())


def evidence(report, witness, case, card, tool):
    paths = sorted((Path(report["input"]) / "trials").glob(f"{case}__t*"))
    ids = {entry.name for entry in paths}
    hits = report["known"].get(card, [])
    if len(hits) >= 20:
        raise ValueError(f"Check archived matcher trial-list truncation for {card}")
    matched = sorted(ids.intersection(hits))
    unavailable = any(
        item["id"] == card and ids.intersection(item["trials"])
        for item in report["unsupported_checks"]
    )
    probes = sum(tool in witness.get(trial, {}).get("tools", []) for trial in ids) if tool else ""
    lines = {
        f"{trial.rsplit('__', 1)[-1]}:L{hit['line']}"
        for trial in matched
        for hit in witness.get(trial, {}).get("hits", [])
        if hit["id"] == card and hit["line"] is not None
    }
    return len(ids), matched, probes, ";".join(sorted(lines)), unavailable


def main():
    mappings = list(csv.DictReader((ROOT / "mapping.csv").open()))
    original = {
        (row["case_key"], row["configuration"])
        for row in csv.DictReader((ROOT.parent / "signature_replay.csv").open())
        if row["k_to_zero"] in {"1", "true"}
    }
    rows = []
    for mapping in mappings:
        relation = mapping["mapping_status"]
        if relation == "none":
            continue
        case, card = mapping["case_key"], mapping["card_id"]
        kb, record = mapping["kb_id"], mapping["maintained_record_id"]
        probe = PROBES.get(record, "") if relation == "maps" else ""
        for config in STREAMS:
            evidence_by_side = []
            for side in ("pre", "post"):
                stem = f"{kb}-{config}-{side}"
                report = read(WORK / f"{stem}.json")
                witness = read(WORK / f"{stem}-witness.json")
                assert report["model_calls"] == 0
                evidence_by_side.append(evidence(report, witness, case, card, probe))
            (n_pre, pre, pre_probe, pre_lines, pre_unsupported), (
                n_post, post, post_probe, post_lines, post_unsupported
            ) = evidence_by_side
            if pre_unsupported or post_unsupported:
                status = "unsupported"
            elif pre and post:
                status = "still_triggered"
            elif not pre and post:
                status = "post_only"
            elif n_pre != 3 or n_post != 3:
                status = "incomplete_observation"
            elif pre:
                status = "dropped_to_zero"
            else:
                status = "no_baseline_hit"
            novel = status == "dropped_to_zero" and relation == "maps" and (case, config) not in original
            rows.append(dict(
                case_key=case, maintained_record_id=record, kb_id=kb, card_id=card,
                mapping_status=relation, detector_kinds=mapping["detector_kinds"], configuration=config,
                pre_replayed=n_pre, post_replayed=n_post, pre_hits=len(pre), post_hits=len(post),
                pre_hit_trials=";".join(pre), post_hit_trials=";".join(post),
                pre_trace_lines=pre_lines, post_trace_lines=post_lines,
                diagnostic_tool=probe, pre_trials_calling_tool=pre_probe, post_trials_calling_tool=post_probe,
                replay_status=status, new_exact_case_configuration=str(novel).lower(), model_calls=0,
            ))

    with (ROOT / "replay.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(Counter((row["mapping_status"], row["replay_status"]) for row in rows))


if __name__ == "__main__":
    main()
