"""Per-trial evidence for arp_cache_poisoning (client_10_1): pingmesh coverage, host inspection, MAC seen.

Usage: arp_evidence.py <label> <trial_dir> ...  Prints one JSON row per trial with messages.jsonl line numbers.
"""
import json, re, sys
from pathlib import Path

HOST, IP = "client_10_1", "10.0.10.12"
MACS = {"00:11:22:33:44:55": "placeholder", "32:94:9c:16:d9:2c": "derived", "02:00:00:00:00:01": "vgw"}


def text_of(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(text_of(x.get("text", x.get("content", ""))) if isinstance(x, dict) else str(x) for x in c)
    if isinstance(c, dict):
        return json.dumps(c)
    return str(c)


def calls(path):
    """Yield (line, tool, input_dict, output_text) for Claude- and Codex-format messages.jsonl."""
    pending = {}
    for n, line in enumerate(open(path), 1):
        e = json.loads(line)
        if e.get("phase") != "diagnosis":
            continue
        if e.get("event") == "tool_end":
            inp = e.get("input")
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp)
                except ValueError:
                    inp = {"raw": inp}
            yield n, str(e.get("tool", "")), inp or {}, text_of(e.get("output"))
            continue
        msg = (e.get("claude_event") or {}).get("message") or {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                pending[b["id"]] = (b["name"].split("__")[-1], b.get("input") or {})
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                tool, inp = pending.pop(b["tool_use_id"])
                yield n, tool, inp, text_of(b.get("content"))


def pingmesh_anomaly_hosts(out):
    out = out.replace('\\"', '"')
    m = re.search(r'"anomalies"\s*:\s*\[(.*?)\]', out, re.S)
    return m.group(1) if m else None


def review(label, trial):
    trial = Path(trial)
    row = {"arm": label, "trial": trial.name[-3:]}
    row["rca_f1"] = json.loads((trial / "eval_metrics.json").read_text())["rca_f1"]
    sub = json.loads((trial / "submission.json").read_text())
    row["submitted"] = [(c.get("fault_type"), c.get("resource_id")) for c in sub.get("root_causes", [])]
    pm = []
    for n, tool, inp, out in calls(trial / "messages.jsonl"):
        if "pingmesh" in tool:
            anomalies = pingmesh_anomaly_hosts(out)
            args = {k: v for k, v in inp.items() if k in ("sources", "targets", "max_pairs")}
            covers = HOST in json.dumps(args) or not (inp.get("sources") or inp.get("targets"))
            pm.append({"L": n, "default_endpoints": not (inp.get("sources") or inp.get("targets")),
                       "args_name_host": HOST in json.dumps(args),
                       "anomaly_mentions_host": bool(anomalies and (HOST in anomalies or IP in anomalies)),
                       "anomalies_empty": anomalies is not None and anomalies.strip() == "",
                       "truncated": "output was too long" in out})
        cmd = json.dumps(inp)
        on_host = inp.get("host_name") == HOST or HOST in cmd and "exec" in tool
        if on_host and "first_exec_on_host" not in row:
            row["first_exec_on_host"] = n
        seen = [name for mac, name in MACS.items() if mac in out.lower() and on_host]
        if seen and re.search(r"neigh|arp", cmd, re.I) and "first_arp_table_on_host" not in row:
            row["first_arp_table_on_host"] = n
            row["macs_seen_on_host"] = seen
        if on_host and "ether daddr" in out and "nft_rule_seen" not in row:
            row["nft_rule_seen"] = n
    row["pingmesh_calls"] = len(pm)
    row["first_pingmesh_flags_host"] = next((p["L"] for p in pm if p["anomaly_mentions_host"]), None)
    row["pingmesh"] = pm[:4]
    return row


if __name__ == "__main__":
    args = sys.argv[1:]
    for label, trial in zip(args[::2], args[1::2]):
        print(json.dumps(review(label, trial)))
