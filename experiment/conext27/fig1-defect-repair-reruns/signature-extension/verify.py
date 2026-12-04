"""Verify the supplemental signature counts from the released tables."""
from collections import Counter
import csv
from pathlib import Path

package = Path(__file__).resolve().parents[2]
with (package / "labels/signature-extension-mapping.csv").open() as stream:
    mapping = list(csv.DictReader(stream))
with (package / "tables/signature-extension/replay.csv").open() as stream:
    replay = list(csv.DictReader(stream))
assert len(mapping) == 60 and len({(r["case_key"], r["kb_id"]) for r in mapping}) == 40
assert len(replay) == 120 and all(row["model_calls"] == "0" for row in replay)
exact = [r for r in replay if r["mapping_status"] == "maps" and r["replay_status"] == "dropped_to_zero"]
novel = {(r["maintained_record_id"], r["configuration"], r["pre_hits"], r["post_hits"])
         for r in exact if r["new_exact_case_configuration"] == "true"}
assert len(exact) == 10 and novel == {
    ("SIG-K8S-PINGMESH-CLIENT-ONLY", "opus", "3", "0"),
    ("HARNESS-K3S-NODES-NO-CAPTURE-TOOL", "qwen", "1", "0"),
}
assert sum(r["mapping_status"] == "maps" and int(r["post_hits"]) > 0 for r in replay) == 0
print(Counter((r["mapping_status"], r["replay_status"]) for r in replay))
for item in sorted(novel):
    print(*item)
