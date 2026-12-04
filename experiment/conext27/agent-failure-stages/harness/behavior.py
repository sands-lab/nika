"""Extract common diagnosis behavior metrics from the archived tool transcripts."""

from bisect import bisect_right
from collections import Counter
import json
from pathlib import Path
import re
import statistics

import pairs
from nika.audit.trace import parse_messages
from trajectory import arguments
from s1 import targets_resource, TARGET_FIELDS, values, tokens
from static_s2 import POLICY
from run_static import read_csv, write_csv

LOCAL_TOOLS = {
    "agent", "bash", "edit", "listmcpresourcestool", "list_mcp_resources",
    "list_mcp_resource_templates", "local_shell", "read", "readmcpresourcedirtool",
    "readmcpresourcestool", "readmcpresourcetool", "read_mcp_resource", "task",
    "toolsearch", "update_plan", "writefile",
}


def tool_actions(trace):
    steps, bad = parse_messages(trace)
    if bad:
        raise ValueError(f"{trace} has {bad} malformed records")
    # Codex and ReAct can omit the server for network tool attempts.
    calls = [s for s in steps if s.phase == "diagnosis" and s.kind == "tool_call"
             and (s.server or s.tool.lower() not in LOCAL_TOOLS)]
    lookup = {s.call_id: s for s in calls if s.call_id}
    outputs = [s for s in steps if s.phase == "diagnosis" and s.kind == "tool_result" and s.call_id in lookup]
    errors = {}
    for s in outputs:
        if s.is_error or POLICY.tool_error_regex.search(s.text):
            errors.setdefault(s.call_id, s)
    return calls, lookup, outputs, errors, steps


def probe_targets(tool, args, names):
    result = set().union(*(values(args.get(field)) for field in TARGET_FIELDS))
    if tool == "p4rt_exec":
        argv = tokens(str(args.get("args") or ""))
        result.update(argv[i+1] for i, arg in enumerate(argv[:-1]) if arg == "--switch")
        result.update(arg.partition("=")[2] for arg in argv if arg.startswith("--switch="))
    return result & names


def metric_rows(row, trial_path=None):
    sub, trial = row["submission"], row["trial"]
    path = trial_path if trial_path is not None else pairs.TRAJ / sub / "trials" / trial
    run = json.loads((path/"run.json").read_text())
    case = pairs.CATALOGS[row["revision_candidates"][0]][row["fingerprint"]]
    resources = [item["resource"] for item in case.get("root_causes", [])]
    trace = path/"messages.jsonl"
    calls, lookup, outputs, errors, steps = tool_actions(trace)
    all_tools = [s.tool for s in steps if s.phase == "diagnosis" and s.kind == "tool_call"]
    from trajectory import Call
    args = {s.index: arguments(s.text) for s in calls}
    context = run.get("metadata") or {}
    names = set((context.get("machine_identities") or {}).keys())
    if not names:
        for s in calls:
            names.update(a for field in ("host_name","device_name","device","node","client_host_name","server_host_name")
                         for a in values(args[s.index].get(field)))
    command_set = {
        (s.tool, " ".join(arg.split())) for s in calls
        for field in ("command","args") if isinstance(arg := args[s.index].get(field), str)
    }
    positions = [s.line for s in calls]
    response = Counter()
    for call_id, err in errors.items():
        src = lookup[call_id]
        next_i = bisect_right(positions, err.line)
        if next_i == len(calls):
            response["no_later_tool"] += 1
            continue
        nxt = calls[next_i]
        category = ("switch_tool" if nxt.tool != src.tool else
                    "retry_same_args" if args[nxt.index] == args[src.index] else "change_args_same_tool")
        response[category] += 1
    first = next((i for i,s in enumerate(calls,1)
                  if any(targets_resource(Call(s.line,s.tool,args[s.index]), resource) for resource in resources)), None)
    devices = set().union(*(probe_targets(s.tool,args[s.index],names) for s in calls))
    max_event = False
    end_reason = ""
    requests, assistant_ids = [], set()
    for lineno, raw in enumerate(trace.open(), 1):
        event=json.loads(raw)
        if event.get("phase") != "diagnosis":
            continue
        kind = event.get("event")
        if kind == "llm_start":
            requests.append(lineno)
        elif kind == "assistant":
            message_id = ((event.get("claude_event") or {}).get("message") or {}).get("id")
            if message_id and message_id not in assistant_ids:
                assistant_ids.add(message_id)
                requests.append(lineno)
        if kind == "max_steps_reached" or (kind == "result" and (event.get("claude_event") or {}).get("subtype") == "error_max_turns"):
            max_event=True
        if event.get("event") in {"agent_error","subprocess_stall","agent_timeout","timeout"}:
            end_reason=event["event"]
    step_count = int(row["steps"]) if row.get("steps") else None
    submitted = int(row["score_status"] == "scored")
    attempted_submission = any(s.phase == "submission" and s.tool == "submit" and s.kind == "tool_call" for s in steps)
    observed_calls = {s.call_id for s in outputs}
    first_request = bisect_right(requests, calls[first-1].line) if first else 0
    return row | {
        "diagnosis_tool_calls": len(calls),
        "diagnosis_tool_types": len({s.tool for s in calls}),
        "all_diagnosis_tool_calls": len(all_tools), "all_diagnosis_tool_types": len(set(all_tools)),
        "scope_fault": int(bool(resources)), "first_touch_tool_step": first,
        "recorded_diagnosis_requests": len(requests), "first_touch_request_step": first_request or None,
        "devices": len(devices), "commands": len(command_set),
        "observed_tool_outcomes": len(observed_calls),
        "structured_tool_errors": len(errors),
        "error_retry_same_args": response["retry_same_args"],
        "error_switch_tool": response["switch_tool"],
        "error_change_args_same_tool": response["change_args_same_tool"],
        "error_no_later_tool": response["no_later_tool"],
        "error_no_later_tool_then_submission": response["no_later_tool"] if attempted_submission else 0,
        "error_no_later_tool_no_submission": 0 if attempted_submission else response["no_later_tool"],
        "attempted_submission": int(attempted_submission),
        "submitted": submitted,
        "stop_before_cap": int(step_count is not None and step_count < 100 and not max_event),
        "stop_before_cap_no_submission": int(not submitted and step_count is not None and step_count < 100 and not max_event),
        "step_limit": int(max_event or step_count is not None and step_count >= 100),
        "observed_abort": end_reason,
    }, Counter(s.tool for s in calls), Counter(all_tools)


def main():
    rows, kinds = [], Counter()
    for row in read_csv(pairs.OUT/"trial_inventory.csv"):
        derived, calls, all_calls = metric_rows(row)
        rows.append(derived)
        for scope, counts in (("diagnosis_network_attempts", calls), ("all_diagnosis_attempts", all_calls)):
            for tool, n in counts.items():
                kinds[row["submission"], scope, tool] += n
    write_csv(pairs.OUT/"behavior_trials.csv", list(rows[0]), rows)
    by_id = {(r["submission"],r["trial"]):r for r in rows}
    summary = []
    pairs_rows = read_csv(pairs.OUT/"rca_pairs.csv")
    pair_tool = []
    # Every configuration participates with the same retained row set, except where explicitly noted.
    for (sub, scope, tool), n in sorted(kinds.items()):
        summary_n = sum(v for (s, r, _),v in kinds.items() if s == sub and r == scope)
        pair_tool.append({"submission":sub,"scope":scope,"tool":tool,"calls":n,"fraction":n/summary_n})
    write_csv(pairs.OUT/"tool_distribution.csv", list(pair_tool[0]), pair_tool)
    groups = {}
    for r in pairs_rows:
        l = by_id[r["left_submission"],r["left_trial"]]
        rr = by_id[r["right_submission"],r["right_trial"]]
        groups.setdefault(r["comparison"], []).append((l,rr))
    metrics = (
        "steps","tool_calls","diagnosis_tool_calls","diagnosis_tool_types","first_touch_tool_step",
        "all_diagnosis_tool_calls","all_diagnosis_tool_types",
        "recorded_diagnosis_requests","first_touch_request_step",
        "devices","commands","attempted_submission","submitted","stop_before_cap","stop_before_cap_no_submission",
        "step_limit","in_tokens","out_tokens",
    )
    for name, pair in groups.items():
        for metric in metrics:
            vals = [(float(a[metric]),float(b[metric])) for a,b in pair
                    if a.get(metric) not in (None,"") and b.get(metric) not in (None,"")]
            summary.append({
                "comparison":name,"metric":metric,"left_denominator":len(vals),"right_denominator":len(vals),
                "left":statistics.mean(a for a,b in vals) if vals else "",
                "right":statistics.mean(b for a,b in vals) if vals else "",
                "delta":statistics.mean(b-a for a,b in vals) if vals else "",
            })
        for label, numerator, denominator in (
            ("touch_rate","first_touch_tool_step","scope_fault"),
            ("tool_error_rate","structured_tool_errors","observed_tool_outcomes"),
            *((field,field,"structured_tool_errors") for field in (
                "error_retry_same_args","error_switch_tool","error_change_args_same_tool","error_no_later_tool",
                "error_no_later_tool_then_submission","error_no_later_tool_no_submission")),
        ):
            a, b = zip(*pair)
            an, bn = (sum(int(r[denominator]) for r in side) for side in (a,b))
            if label == "touch_rate":
                av, bv = (sum(r[numerator] is not None for r in side) for side in (a,b))
            else:
                av, bv = (sum(int(r[numerator]) for r in side) for side in (a,b))
            summary.append({
                "comparison":name,"metric":label,"left_denominator":an,"right_denominator":bn,
                "left":av/an if an else "","right":bv/bn if bn else "",
                "delta":bv/bn-av/an if an and bn else "",
            })
    write_csv(pairs.OUT/"behavior_summary.csv",list(summary[0]),summary)
    print(len(rows),"trial metrics",len(summary),"paired metrics")


if __name__ == "__main__":
    main()
