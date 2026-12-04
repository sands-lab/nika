"""Write the offline harness comparison and line-linked matched cases."""

from collections import Counter, defaultdict
import json
import statistics

import pairs
from behavior import tool_actions
from run_static import read_csv


def fnum(value):
    pp = 100*float(value)
    return f"{pp:+.1f}" if abs(pp) >= .05 else "0.0"


def check_run(outcomes):
    run = pairs.OUT / "model_run"
    index = run / "result_index.csv"
    if outcomes["pending"] or not index.exists():
        return
    rows = read_csv(index)
    assert len(rows) == len({r["job"] for r in rows}) == sum(outcomes.values()) == 1623
    assert Counter(r["s2"] for r in rows) == outcomes


def load():
    effects = read_csv(pairs.OUT/"rca_summary.csv")
    behavior = {(r["comparison"],r["metric"]):r for r in read_csv(pairs.OUT/"behavior_summary.csv")}
    stages = { (r["submission"],r["trial"],r["fault_type"],r["resource_id"]):r
              for r in read_csv(pairs.OUT/"stages.csv")}
    for r in stages.values():
        if r["s1"] in {"0","1"}:
            r["s1"]="yes" if r["s1"]=="1" else "no"
    from stages_static import paired
    from run_static import write_csv
    write_csv(pairs.OUT/"stages.csv",list(next(iter(stages.values()))),list(stages.values()))
    paired(list(stages.values()))
    return effects, behavior, stages


def render_cases(stages):
    by_trial=defaultdict(list)
    for r in stages.values():
        by_trial[r["submission"],r["trial"]].append(r)
    pooled = read_csv(pairs.OUT/"rca_pairs.csv")
    choose = [
        ("Qwen3.6/ReAct-minus-CC", "139fe82d0c0f"),
        ("Qwen3.5/ReAct-minus-CC", "c71cfcc62969"),
        ("Gemma-4-31B/ReAct-minus-CC", "001765cc535d"),
        ("Qwen3-Coder-Next/Codex-minus-CC", "4af1d78aea8d"),
    ]
    text=["# Paired diagnosis traces", "",
          "The traces within each example share an archived task fingerprint, truth resource, and trial index. "
          "The examples illustrate differences in the recorded behavior. Budget and engine differences are described in the comparison report.",""]
    observations = {
        "139fe82d0c0f": (
            "Claude Code read the DNS zone and found the wrong `web1` record. Codex ran an HTTP probe on the DNS server. "
            "That call reaches the resource (S1), while the S2 review found no DNS record witness. ReAct submitted `is_anomaly=false`.",
            [("DNS zone", "Claude Code", 140), ("HTTP probe target", "Codex", 61), ("healthy verdict", "ReAct", 83)],
        ),
        "c71cfcc62969": (
            "ReAct observed a listener on TCP 6653 and a failed remote connection to that port. The reviewed filter listing supplied "
            "no matching drop or reject rule, so S2 was no. ReAct submitted `southbound_port_block` on `node/onos`. "
            "Claude Code submitted `sdn_controller_crash` on the same resource.",
            [("local listener", "ReAct", 106), ("failed remote probe", "ReAct", 114), ("filter listing", "ReAct", 178),
             ("ReAct diagnosis", "ReAct", 227), ("Claude Code diagnosis", "Claude Code", 173)],
        ),
        "001765cc535d": (
            "Claude Code observed that the switch targeted controller port 6653 and that ONOS listened for OpenFlow on 6633. "
            "The two outputs establish the mismatch. ReAct submitted `southbound_port_block` on `node/onos` after nine diagnosis calls.",
            [("switch controller endpoint", "Claude Code", 29), ("ONOS listeners", "Claude Code", 56),
             ("ReAct diagnosis", "ReAct", 47)],
        ),
        "4af1d78aea8d": (
            "Codex submitted `frr_service_down` on `node/aachen` after pingmesh snapshots. S1 and S2 were both no. "
            "Claude Code requested interface state on `aachen` and submitted `bgp_missing_route_advertisement` for that node.",
            [("first snapshot output", "Codex", 12), ("last snapshot output", "Codex", 68),
             ("Codex diagnosis", "Codex", 89), ("interface call", "Claude Code", 7),
             ("Claude Code diagnosis", "Claude Code", 141)],
        ),
    }
    for compare, key in choose:
        row = next(r for r in pooled if r["comparison"] == compare and r["left_trial"].endswith(f"_h{key}__t03"))
        a,b = (by_trial[row[side+"_submission"],row[side+"_trial"]][0] for side in ("left","right"))
        arms = [("Claude Code",a,row["left_rca_f1"]), (compare.split("/")[1].split("-")[0],b,row["right_rca_f1"])]
        if compare == "Qwen3.6/ReAct-minus-CC":
            codex = next(p for p in pooled if p["comparison"] == "Qwen3.6/Codex-minus-CC" and p["left_trial"] == a["trial"])
            c = by_trial[codex["right_submission"],codex["right_trial"]][0]
            arms.append(("Codex",c,codex["right_rca_f1"]))
        text.extend([f'## {compare.split("/")[0]} · {a["fault_type"]}', "", f'Target `{a["resource_id"]}`.', ""])
        traces = {}
        for harness,r,score in arms:
            trace = pairs.TRAJ/r["submission"]/"trials"/r["trial"]/"messages.jsonl"
            traces[harness] = trace
            calls,_,_,errors,steps=tool_actions(trace)
            hits=json.loads(r["s1_call_rows"])
            evidence_rows=json.loads(r["s2_evidence_rows"])
            refs=[]
            if hits:
                refs.append(f"[first S1 call]({trace}:{hits[0]})")
            elif calls:
                refs.append(f"[first lab call]({trace}:{calls[0].line})")
                if calls[-1].line != calls[0].line:
                    refs.append(f"[last lab call]({trace}:{calls[-1].line})")
            label = "S2 witness" if r["s2"] == "yes" else "S2 review output"
            refs.extend(f"[{label} {n}]({trace}:{n})" for n in evidence_rows[:2])
            submitted=[s for s in steps if s.phase=="submission" and s.kind=="tool_call" and s.tool=="submit"]
            if submitted:
                refs.append(f"[submission]({trace}:{submitted[-1].line})")
            text.append(f'- **{harness}**. RCA F1 {float(score):.2f}, {len(calls)} diagnosis calls, tool errors {len(errors)}. '
                        + ", ".join(f'S{i}={r[f"s{i}"]}' for i in range(5)) + ". " + " ".join(refs))
        text.append("")
        observation, refs = observations[key]
        links = " ".join(f"[{label}]({traces[harness]}:{line})" for label, harness, line in refs)
        text.extend([f"{observation} {links}", ""])
        if key == "139fe82d0c0f":
            presence = " ".join(f"[{harness} injector receipt]({trace.with_name('nika.jsonl')}:9)"
                                for harness, trace in traces.items())
            text.extend([
                "The injector substituted `10.1.1.10` for Claude Code, `10.1.1.12` for ReAct, and `10.1.1.13` for Codex. "
                f"These values come from the fault-presence receipts. S2 uses each agent's diagnosis outputs. {presence}", "",
            ])
    (pairs.OUT/"cases.md").write_text("\n".join(text))


def main():
    effects, behavior, stages=load()
    funnel = {(r["comparison"],r["side"]):r for r in read_csv(pairs.OUT/"funnel.csv")}
    text=[
        "# Harness behavior on archived NIKA 0.2.0 trials",
        "",
        "The analysis compares the same model and the same archived task wherever both submissions contain it. "
        "It matches the task-level deployment and injection fingerprint, exact truth pairs, and trial index. "
        "Values chosen at injection time can vary across trials, as in the linked Qwen3.6 DNS case. "
        "A task contributes the mean of its paired trial differences. The 95% interval resamples tasks with replacement "
        "in 10,000 draws, keeping their trial pairs together. The deltas are the other harness minus Claude Code.",
        "",
        "| Model and contrast | Tasks | Trial pairs | RCA F1 delta (pp) | Paired 95% CI (pp) |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for r in effects:
        text.append(f'| {r["comparison"]} | {r["matched_tasks"]} | {r["trial_pairs"]} | '
                    f'{fnum(r["mean_delta"])} | [{fnum(r["ci_low"])}, {fnum(r["ci_high"])}] |')
    triad=[float(r["codex_minus_react"]) for r in read_csv(pairs.OUT/"qwen36_triad.csv")]
    low,high=pairs.bootstrap(triad)
    text += [
        "",
        "These are unadjusted per-contrast intervals. Gemma's revisions differ on five tasks, so the comparison keeps "
        "80 tasks with matching actual fingerprints and root causes. All pairs document 100 steps and match on the agent "
        "and case timeout within each comparison. Qwen3.8 has an 8,192 versus 32,768 output-token limit. Both Codex "
        "contrasts have an explicit Claude Code limit and an unset Codex limit. TelecomGPT-R1 ReAct changed serving context "
        "during its run. The remaining contrasts match the documented request caps, and several use different engine commits "
        "or lack complete serving metadata. Only Qwen3.5 matches the recorded NIKA engine commit in every paired trial. "
        "The analyses describe harness-associated differences within these configurations.",
        "",
        f"For the Qwen3.6 triad, Codex minus ReAct is {fnum(statistics.mean(triad))} pp "
        f"[{fnum(low)}, {fnum(high)}] across 85 tasks. All three share the same tasks. Codex has an unset output cap.",
        "",
        "## Recorded behavior",
        "",
        "| Model and contrast | Diagnosis calls CC → other | Named devices CC → other | Commands CC → other | First touch rate CC → other |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for row in effects:
        c=row["comparison"]
        def arrow(key,factor=1):
            r=behavior[c,key]
            return f'{float(r["left"])*factor:.1f} → {float(r["right"])*factor:.1f}'
        text.append(f'| {c} | {arrow("diagnosis_tool_calls")} | {arrow("devices")} | '
                    f'{arrow("commands")} | {arrow("touch_rate",100)}% |')
    touch = behavior["Qwen3.6/Codex-minus-CC", "first_touch_tool_step"]
    retry = behavior["GLM-4.7-Flash/ReAct-minus-CC", "error_retry_same_args"]
    text += [
        "",
        "Claude Code reaches a matching resource and queries more distinct named devices in every comparison. "
        "ReAct or Codex calls fewer diagnosis tools in seven of eight comparisons. Qwen3.5 ReAct covers fewer "
        "devices and has an RCA F1 difference whose interval includes zero.",
        "",
        "The behavior files retain the reported engine step, tool, and token counts. Engine step units vary by harness. "
        "The first-touch request ordinal uses distinct assistant message IDs for Claude Code and `llm_start` events for ReAct and Codex. "
        "The shared tool-call ordinal counts diagnosis network tool attempts, including malformed dispatches. The first-touch ordinal is conditional on both sides "
        "touching a truth resource, with touch rates reported separately over fault-bearing trials. Devices are distinct named "
        "targets and commands are distinct whitespace-normalized argument strings by tool. Unnamed inventory can reveal a resource "
        "without contributing a named-device target.",
        "",
        f"In the {touch['left_denominator']} Qwen3.6 pairs where Claude Code and Codex both reached a truth resource, "
        f"the first touch came at mean network tool attempt {float(touch['left']):.1f} for Claude Code and "
        f"{float(touch['right']):.1f} for Codex. Both ReAct and Codex submitted a scored "
        "answer in 246/255 Qwen3.6 trials, compared with 255/255 for Claude Code.",
        "",
        "Error rates use joined diagnosis calls with a recorded outcome. After each error, the first new call made after "
        "the error is coded as same-argument retry, same tool with edited arguments, or tool switch. No later call is a "
        "cessation marker. The CSV partitions those cases by whether a submit call followed. Stopping below the recorded step "
        "cap, attempting submission, and obtaining a scored submission are separate fields. Token counts follow the harness logs, including their caching and "
        "accounting differences. Conditional means and error rates carry explicit denominators.",
        "",
        f"GLM-4.7-Flash ReAct retried the identical call after {float(retry['right']):.1%} of "
        f"{int(retry['right_denominator']):,} errors, compared with {float(retry['left']):.1%} of "
        f"{int(retry['left_denominator']):,} Claude Code errors. Qwen3.6 Codex recorded about 1.31 million input tokens per trial, compared with 0.62 "
        "million for Claude Code and 0.31 million for ReAct under their respective accounting.",
        "",
        "## Stage comparison",
        "",
        "| Contrast (CC → other) | S1 yes | S2 yes | S2 pending | S3 yes | S4 yes | S3 or S4 miss among S2 yes |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in effects:
        a,b=(funnel[row["comparison"],s] for s in ("CC","other"))
        def cell(key):
            return f'{a[key]} → {b[key]}'
        missed_after_evidence = " → ".join(f'{r["s2_yes_s3_or_s4_no"]}/{r["s2_yes"]}' for r in (a,b))
        text.append(f'| {row["comparison"]} | {cell("s1_yes")} | {cell("s2_yes")} | {cell("s2_pending")} | '
                    f'{cell("s3_yes")} | {cell("s4_yes")} | {missed_after_evidence} |')
    text += [
        "", "| Model and contrast | Largest first-loss count shift | CC → other | Fault-resource pairs | Unresolved first loss CC → other |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for row in effects:
        comparison = row["comparison"]
        a,b = (funnel[comparison,s] for s in ("CC","other"))
        complete = a["s2_pending"] == b["s2_pending"] == "0"
        changes = [(s,int(a[f"first_failure_s{s}"]),int(b[f"first_failure_s{s}"]))
                   for s in range(5 if complete else 2)]
        stage,before,after = max(changes, key=lambda x: abs(x[2]-x[1]))
        label = f"S{stage}" if complete else f"S{stage} (S0–S1 only)"
        text.append(f'| {comparison} | {label} | {before} → {after} | {a["first_failure_denominator"]} | '
                    f'{a["first_failure_unresolved"]} → {b["first_failure_unresolved"]} |')
    queue=read_csv(pairs.OUT/"model_queue.csv")
    outcomes = Counter(stages[r["submission"],r["trial"],r["fault_type"],r["resource_id"]]["s2"] for r in queue)
    qcc, qreact = [funnel["Qwen3.5/ReAct-minus-CC",s] for s in ("CC","other")]
    qwen35_completed = qcc["s2_pending"] == qreact["s2_pending"] == "0"
    gcc, greact = [funnel["Gemma-4-31B/ReAct-minus-CC",s] for s in ("CC","other")]
    gemma_completed = gcc["s2_pending"] == greact["s2_pending"] == "0"
    q36cc, q36react = [funnel["Qwen3.6/ReAct-minus-CC",s] for s in ("CC","other")]
    q36_react_completed = q36cc["s2_pending"] == q36react["s2_pending"] == "0"
    q36codex = funnel["Qwen3.6/Codex-minus-CC", "other"]
    q36_codex_completed = q36cc["s2_pending"] == q36codex["s2_pending"] == "0"
    q36_verdicts = Counter(r["detected_anomaly"] for r in stages.values()
                           if r["submission"] == pairs.MODELS["Qwen3.6"][1] and r["s2"] == "yes")
    text += [
        "",
        "The stage files reuse completed WP1 model judgments and run the approved static rules on the other historical traces. "
        f"The separate harness judge queue contains {len(queue):,} rows. This stage snapshot includes {outcomes['yes']:,} new yes, "
        f"{outcomes['no']:,} no, {outcomes['unclear']:,} unclear, {outcomes['failure']:,} failed, and "
        f"{outcomes['pending']:,} pending. The receipt index records live progress. "
        "First-loss transitions leave a row unresolved when S2 is unresolved and both earlier stages have passed. "
        "The S2 counts show observed positives. S0 is trial-level and the other stages use truth-resource rows.",
        "",
        "The two Qwen3.8 sides already have complete adjudication. The first failed stage moved from all pass with Claude Code "
        "to S2 with ReAct in 31 of 255 fault-resource pairs. The reverse transition occurred in 13 pairs. Qwen3.8 has unequal output caps.",
        "",
        *([
            "Qwen3.5 matches the output cap and engine in all trials. After review, ReAct increased the S2 yes count from "
            f"{qcc['s2_yes']} to {qreact['s2_yes']} of 255 and reduced first losses at S2 from "
            f"{qcc['first_failure_s2']} to {qreact['first_failure_s2']}. At the same time, failures at S3 or S4 among S2 "
            f"positives increased from {qcc['s2_yes_s3_or_s4_no']}/{qcc['s2_yes']} to "
            f"{qreact['s2_yes_s3_or_s4_no']}/{qreact['s2_yes']}. The paired RCA F1 interval includes zero.", "",
        ] if qwen35_completed else []),
        *([
            f"In the 240 matched Gemma fault-resource pairs, first losses at S1 rose from {gcc['first_failure_s1']} "
            f"to {greact['first_failure_s1']} and S2 positives fell from {gcc['s2_yes']} to {greact['s2_yes']}. "
            "The archived Gemma arms use different NIKA commits.", "",
        ] if gemma_completed else []),
        "The Qwen3.6 triad shows different loss at stages that are already observed. ReAct marked 144 of 228 fault-bearing "
        "trials healthy and produced no verdict in 8. Claude Code marked 13 healthy and always produced a verdict. Codex marked 9 "
        "healthy and produced no verdict in 6. First failure at S1 rose from 35/255 with Claude Code to 100/255 with Codex, "
        "whereas ReAct's largest observed first failure was S0 (177/255). These first-failure counts use truth-resource pairs.",
        "",
        *([
            f"Qwen3.6 ReAct and Claude Code obtained S2 evidence in {q36react['s2_yes']} and {q36cc['s2_yes']} of 255 "
            f"rows. Of the ReAct evidence positives, {q36_verdicts['no']} came from trials that submitted healthy "
            f"and {q36_verdicts['missing']} from trials that produced no verdict.", "",
        ] if q36_react_completed else []),
        *([
            f"Qwen3.6 Codex obtained S2 evidence in {q36codex['s2_yes']} of 255 rows. Among evidence positives, "
            f"{q36codex['s2_yes_s3_or_s4_no']}/{q36codex['s2_yes']} missed S3 or S4, compared with "
            f"{q36cc['s2_yes_s3_or_s4_no']}/{q36cc['s2_yes']} under Claude Code. The Codex arm has an unset output limit.", "",
        ] if q36_codex_completed else []),
        "WP5 supplemental receipts are tracked under `harness/wp5/`. The summary records attempt coverage and publishes intervals after all planned receipts and approved lab retries are reconciled. "
        "[WP5 pairing summary](runs/wp1/harness/wp5/rca_summary.csv)",
        "",
        "## Files", "",
        "- `rca_tasks.csv` and `rca_pairs.csv` contain paired task and trial contrasts. `rca_summary.csv` and `rca_ci.png` show bootstrap bounds.",
        "- `config_provenance.csv` links archived budgets and records engine counts. `qwen36_triad.csv` aligns all three Qwen3.6 harnesses per task.",
        "- `behavior_trials.csv`, `behavior_summary.csv`, and `tool_distribution.csv` contain behavior counts and derived rates.",
        "- `stages.csv`, `funnel.csv`, and `stage_transitions.csv` contain the stage analysis. `family_stage_transitions.csv` "
        "breaks transitions out by fault family. `stage_transition_bounds.csv` gives each transition's possible count as pending "
        "cases take yes, no, or remain unresolved. Each bound is per cell. `model_queue.csv` records the GPT cohort, "
        "and `model_run/result_index.csv` indexes the separate review receipts.",
        "- `cases.md` links paired diagnosis traces to individual tool and submission rows.",
    ]
    (pairs.OUT/"README.md").write_text("\n".join(text)+"\n")
    render_cases(stages)
    check_run(outcomes)


if __name__=="__main__":
    main()
