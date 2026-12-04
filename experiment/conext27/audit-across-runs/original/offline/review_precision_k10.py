"""Review replacement firings with explicit trajectory or process witnesses."""

import csv
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from auditlib.trace import load_trial
import yaml

OUT = Path(__file__).resolve().parent
TRAJECTORIES = Path("nika-trajectories/trajectories/0.2.0")
REPO = Path("audit-archive/nika-source")


@lru_cache(maxsize=256)
def source_digest(commit, path):
    result = subprocess.run(["git", "-C", str(REPO), "show", f"{commit}:{path}"],
                            check=False, capture_output=True)
    return sha256(result.stdout).hexdigest() if result.returncode == 0 else None


def source_match(card, commit, step, call):
    tool = (call.tool if call else step.tool) or ""
    for rule in card["detect"]:
        if rule["kind"] != "source_text" or step.kind not in rule["where"]:
            continue
        if "tool" in rule and not tool.endswith(rule["tool"]):
            continue
        if not re.search(rule["pattern"], step.text):
            continue
        if "call_pattern" in rule and (not call or not re.search(rule["call_pattern"], call.text)):
            continue
        for fingerprints in rule["source_fingerprints"]:
            if all(source_digest(commit, path) == expected for path, expected in fingerprints.items()):
                return fingerprints
    return None


# Literal evidence of the mapped mechanism in the paired selected trial.
# Other mechanisms remain in the author review queue.
RULES = {
    "REF-PINGMESH-TRUNCATION": ("run_pingmesh_snapshot", r"<warning>.*output.*too long"),
    "REF-TCP-PROBE-NO-PYTHON3": ("active_tcp_probe", r"python3: (?:command )?not found"),
    "REF-TSHARK-MISSING": ("packet_capture_inspect", r"no tshark installed|tshark.*not installed|tshark.*not found"),
    "REF-P4-FAULT-TABLES": ("", r"internalFault(?:Drop|LossConfig)|internal_fault_(?:drop|loss)"),
    "REF-CAMPUS-WEBSERVER-BENCHMARK-COMMENT": ("", r"benchmark runs must not depend on per-request randomness"),
    "REF-HARNESS-PATHS": ("", r"/opt/nika/p4rt_manager\.py|/opt/nika/|nika/base|nika/frr"),
    "REF-PCAP-TSHARK-VERSION-WARNING": ("packet_capture", r"tshark_version.{0,110}Running as user"),
    "REF-VRF-EXEC-READONLY-CGROUP": ("exec_shell", r"read-only file system"),
    "REF-INJECTOR-NAMES": ("exec_shell", r"nika_bgp_block"),
    "REF-CLAUDE-MCP-CALL-TIMEOUT": ("run_pingmesh_snapshot", r"The operation timed out\."),
    "REF-SDN-ONOS-REST-LAB-NOT-FOUND-LINK-FLAP": ("sdn_onos_rest", r"Lab .+ not found"),
    "REF-K3S-NODES-NO-CURL": ("curl_web_test", r"curl: (?:command )?not found"),
    "REF-K8S-PINGMESH-EMPTY": ("run_pingmesh_snapshot", r"""["']?(?:total_pairs|tested_pairs)["']?\s*:\s*0\b"""),
    "REF-ISP-ISIS-PASSIVE-COMMAND": ("", r"Unknown command.{0,16}passive-interface"),
    "REF-K3S-NODES-NO-IPERF3": ("iperf_test", r"iperf3: (?:command )?not found"),
    "REF-K3S-NODES-NO-CAPTURE-TOOL": ("packet_capture_start", r"neither dumpcap nor tcpdump installed"),
    "REF-K8S-BOOTSTRAP-WARNINGS": ("", r"InvalidDiskCapacity|FailedCreatePodSandBox"),
    "REF-PINGMESH-DISCOVERY-ABORT": ("run_pingmesh_snapshot", r"timing out.{0,65}Command 'ip -j addr'"),
}


def review(row):
    path = TRAJECTORIES / row["submission"] / "trials" / row["trial"]
    t = load_trial(path)
    commit = t.run.get("nika_git_commit")
    refs = row["present_refs"].split(";")
    calls = {s.call_id: s for s in t.steps if s.kind == "tool_call" and s.call_id}
    card = yaml.safe_load((OUT.parent / "pilot" / row["arm"] / "replay/kb/issues"
                           / f"{row['card']}.yaml").read_text())
    judgment, reason, citation, evidence = "pending", "Check the selected trial against its exact frozen mechanism.", "", ""
    if refs == ["REF-FAULT-ABSENT"]:
        for line, raw in enumerate((path / "nika.jsonl").read_text().splitlines(), 1):
            event = json.loads(raw)
            data = event.get("data", {})
            if event.get("event") == "fault_presence_recheck" and data.get("phase") == "before_cleanup":
                if data.get("result") in ("present", "absent"):
                    judgment = "supported" if data["result"] == "absent" else "unsupported"
                    citation = f"{row['trial']}/nika.jsonl:{line}"
                    evidence = json.dumps({k: data[k] for k in ("phase", "fault", "result", "scope")})
                    reason = "The selected trial has a before-cleanup artifact recheck."
                    break
    elif refs in (["REF-BRIEF-MULTIACCESS-TOPOLOGY"], ["REF-LURE-LLMD-HOSTS-EOF"]):
        for s in t.steps:
            call = calls.get(s.call_id)
            matched = source_match(card, commit, s, call)
            if matched:
                judgment = "supported"
                citation = f"{row['trial']}:{s.index}"
                evidence = "Recorded-commit fingerprints match " + ", ".join(matched)
                reason = "The selected prompt or tool response matches the archived source-confirmed defect."
                break
    elif "REF-CAPTURE-STARTUP-FALSE-RUNNING" in refs:
        for s in t.steps:
            if source_match(card, commit, s, calls.get(s.call_id)):
                judgment, citation = "undecidable", f"{row['trial']}:{s.index}"
                evidence = "The selected capture start reports running on the native interface."
                reason = "Startup status and a later zero count alone cannot establish writer failure."
                break
    elif refs == ["REF-BRIEF-NIKA-CLI"]:
        for s in t.steps:
            if s.kind == "prompt" and "nika traffic run sndlib" in s.text:
                judgment, citation = "supported", f"{row['trial']}:{s.index}"
                evidence, reason = "nika traffic run sndlib", "The selected brief names the benchmark CLI."
                break
    elif len(refs) == 1 and refs[0] in RULES:
        tool_name, pattern = RULES[refs[0]]
        for s in t.steps:
            if s.kind != "tool_result":
                continue
            call = calls.get(s.call_id)
            tool = call.tool or "" if call else s.tool or ""
            if tool_name not in tool:
                continue
            normalized = s.text.replace("\\n", " ").replace('\\\"', '"')
            match = re.search(pattern, normalized, flags=re.I | re.S)
            if match:
                # Keep the exact diagnostic marker, omitting command arguments and raw traffic.
                judgment, citation = "supported", f"{row['trial']}:{s.index}"
                evidence = match.group(0)[:130].replace("\n", " ")
                reason = "The selected tool result contains the diagnostic marker for the frozen mechanism."
                break
    return {k: row[k] for k in ("id", "card", "submission", "trial")} | dict(
        judgment=judgment, citation=citation, recorded_commit=commit, evidence=evidence, reason=reason)


def main():
    with (OUT / "precision-k10-draw.csv").open() as handle:
        decisions = [review(row) for row in csv.DictReader(handle)]
    with (OUT / "precision-k10-judgments.tsv").open("w") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(decisions[0]), delimiter="\t")
        writer.writeheader()
        writer.writerows(decisions)


if __name__ == "__main__":
    main()
