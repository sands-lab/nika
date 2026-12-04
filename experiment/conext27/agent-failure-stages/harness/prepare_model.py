"""Prepare blinded model packets for historical harness cases without model calls."""

import json
from pathlib import Path

import pairs
import run_revised
from evidence import identifier
from inventory import verify_snapshot, HF_REVISION
from run_static import read_csv, write_csv
from trajectory import ROOT


def main():
    queue = read_csv(pairs.OUT/"model_queue.csv")
    out = pairs.OUT/"model_packets"
    out.mkdir(exist_ok=True)
    definitions = {r["fault_type"]:r for r in read_csv("witness_feasibility.csv")}
    oracle = json.loads(Path("oracle_evidence.json").read_text())
    files = json.loads((ROOT/".cache/huggingface/trees"/f"{HF_REVISION}.json").read_text())["files"]
    for sub in {s for pool in pairs.MODELS.values() for s in pool}:
        print(sub, verify_snapshot(sub, files), "verified Git or LFS hashes")
    manifest = []
    for row in queue:
        job = identifier(row)
        p=out/f"{job}.json"
        packet=run_revised.packet(row,definitions,oracle)
        p.write_text(json.dumps(packet,ensure_ascii=False)+"\n")
        manifest.append({
            "job":job,"submission":row["submission"],"trial":row["trial"],
            "fault_type":row["fault_type"],"resource_id":row["resource_id"],"packet":str(p),
            "source":row["s2_reason"],"output_rows":sum(len(c["outputs"]) for c in packet["tool_window"]),
        })
    assert len({r["job"] for r in manifest})==len(queue)
    write_csv(pairs.OUT/"model_packet_manifest.csv",list(manifest[0]),manifest)
    print(len(manifest),"blinded packets prepared without inference")


if __name__=="__main__":
    main()
