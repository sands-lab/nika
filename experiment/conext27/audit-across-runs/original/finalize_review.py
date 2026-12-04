"""Publish author-approved review results and a post-freeze candidate ledger."""

from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path

WP = Path(__file__).resolve().parent
REVIEW = WP / "review"
OFFLINE = WP / "offline"
INPUTS = Path("audit-archive/refexp/final/inputs")


def read_csv(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path, rows):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def main():
    source = REVIEW / "recomputed-results.csv"
    checksum = sha256(source.read_bytes()).hexdigest()
    primary = []
    for row in read_csv(source):
        if row["mapping"] != "reviewed":
            continue
        row["k"] = row.pop("K")
        primary.append({"k": row.pop("k"), **row,
                        "source_file": "review/recomputed-results.csv", "source_sha256": checksum})
    assert len(primary) == 33
    assert {(row["arm"], row["discovery"], row["recognized"])
            for row in primary if row["k"] == "10"} == {
                ("gpt", "67", "318"), ("qthink", "73", "393"), ("union", "86", "470")}
    write_csv(OFFLINE / "formal-results.csv", primary)

    queue = {row["card"]: row for row in read_csv(OFFLINE / "author-card-review.csv")}
    decisions = read_csv(REVIEW / "decisions.csv")
    assert set(queue) == {row["card_id"] for row in decisions}
    assert Counter(row["decision"] for row in decisions) == {
        "new_mechanism": 78, "undecidable": 153, "maps": 49, "false_positive": 11}
    membership = json.loads((INPUTS / "presence.json").read_text())
    ledger, overlay = [], []
    for row in decisions:
        origin = queue[row["card_id"]]
        if row["decision"] == "new_mechanism":
            ledger.append(dict(entry_type="card", entry_id=f"{origin['arm']}:{row['card_id']}",
                               arm=origin["arm"], k=origin["K"], submission=origin["submission"],
                               card_id=row["card_id"], label=row["decision"],
                               evidence_path=row["evidence_path"], evidence_excerpt=row["evidence_excerpt"],
                               confidence=row["confidence"], follow_up=row["note"],
                               primary_reference_member="false", source_file="review/decisions.csv"))
        if row["decision"] == "maps":
            for ref in row["reference_ids"].split(";"):
                overlay.append(dict(arm=origin["arm"], k=origin["K"], submission=origin["submission"],
                                    card_id=row["card_id"], reference_id=ref,
                                    included_primary=str(origin["submission"] in membership[ref]).lower(),
                                    evidence_path=row["evidence_path"],
                                    source_file="review/decisions.csv"))
    assert len(overlay) == 51 and sum(r["included_primary"] == "true" for r in overlay) == 41
    write_csv(OFFLINE / "formal-review-overlay.csv", overlay)

    report = (REVIEW / "REPORT.md").read_text().split("## Candidate presence\n", 1)[1]
    candidates = [line for line in report.splitlines() if line.startswith("| ")][1:]
    assert len(candidates) == 7
    for i, line in enumerate(candidates, 1):
        title, verdict, evidence = [field.strip() for field in line.strip("|").split("|")]
        ledger.append(dict(entry_type="candidate_defect", entry_id=f"WP6-C{i:02d}",
                           arm="", k="", submission="", card_id="", label=verdict,
                           evidence_path="review/REPORT.md#candidate-presence", evidence_excerpt=title,
                           confidence="", follow_up=evidence, primary_reference_member="false",
                           source_file="review/REPORT.md"))
    assert len(ledger) == 85
    write_csv(OFFLINE / "candidate-ledger.csv", ledger)
    print("33 primary result rows, 51 reviewed links with 41 admitted, 85 candidate ledger rows")


if __name__ == "__main__":
    main()
