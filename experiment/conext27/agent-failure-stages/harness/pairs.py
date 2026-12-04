"""Pair archived submissions and compute task-cluster bootstrap contrasts."""

from collections import Counter
import json
from pathlib import Path
import random
import statistics
import sys

import nika
import yaml

nika.__path__.append("nika/src/nika")
from nika.workflows.benchmark.resume import benchmark_row_fingerprint
from nika.workflows.benchmark.trials import case_key_for_row
from nika.problems.rca import RootCause

from run_static import read_csv, write_csv
from trajectory import ROOT

OUT = Path("harness")
TRAJ = ROOT / "trajectories/0.2.0"
SCORES = Path("inputs/submissions/0.2.0")
MODELS = {
    "Qwen3.8": ("20261010_claude_code_qwen3_8_27b_fp8", "20261011_react_qwen3_8_27b_fp8"),
    "Qwen3.5": ("20261014_claude_code_qwen3_5_27b", "20261014_react_qwen3_5_27b"),
    "Gemma-4-31B": ("20261012_claude_code_gemma_4_31b_it", "20261012_react_gemma_4_31b_it"),
    "Qwen3.6": ("20261007_claude_code_qwen3_6_35b_a3b_fp8", "20261007_react_qwen3_6_35b_a3b_fp8",
                "20261008_codex_qwen3_6_35b_a3b_fp8"),
    "GLM-4.7-Flash": ("20261014_claude_code_glm_4_7_flash", "20261015_react_glm_4_7_flash"),
    "TelecomGPT-R1": ("20261013_claude_code_telecomgpt_r1", "20261013_react_telecomgpt_r1"),
    "Qwen3-Coder-Next": ("20261019_claude_code_qwen3_coder_next_fp8", "20261020_codex_qwen3_coder_next_fp8"),
}
ALIASES = {
    "20261007_claude_code_qwen3_6_35b_a3b_fp8": "20261007_qwen3_6_35b_a3b_claudecode",
    "20261007_react_qwen3_6_35b_a3b_fp8": "20261007_qwen3_6_35b_a3b_langgraph",
    "20261008_codex_qwen3_6_35b_a3b_fp8": "20261008_qwen3_6_35b_a3b_codex",
}
# Documented request caps from the archived READMEs (the token cap is unset for Codex).
CAPS = {
    "Qwen3.8": (14400, 15000, (8192, 32768)),
    "Qwen3.5": (14400, 15000, (32768, 32768)),
    "Gemma-4-31B": (14400, 15000, (32768, 32768)),
    "Qwen3.6": (7200, 7800, (8192, 8192, None)),
    "GLM-4.7-Flash": (14400, 15000, (32768, 32768)),
    "TelecomGPT-R1": (14400, 15000, (32768, 32768)),
    "Qwen3-Coder-Next": (1800, 2400, (8192, None)),
}
CATALOGS = {
    rev: {benchmark_row_fingerprint(case): case
          for case in yaml.safe_load(open(f"inputs/test-{rev}.yaml"))["cases"]}
    for rev in "AB"
}


def truth(records):
    return tuple(sorted(RootCause.model_validate(x).pair_key() for x in records))


def index(sub):
    output = {}
    leaderboard = SCORES / ALIASES.get(sub, sub) / "results/trials"
    for path in sorted((TRAJ / sub / "trials").iterdir()):
        run = json.loads((path / "run.json").read_text())
        fp = run["benchmark_fingerprint"]
        trial = json.loads((leaderboard / path.name / "result.json").read_text())
        assert trial["metrics"] == json.loads((path / "eval_metrics.json").read_text()), path
        local_truth = truth(json.loads((path / "ground_truth.json").read_text())["root_causes"])
        revisions = [
            rev for rev, cases in CATALOGS.items()
            if fp in cases and truth(cases[fp].get("root_causes") or []) == local_truth
        ]
        idx = (fp, local_truth, trial["trial_index"])
        assert idx not in output, (sub, path.name)
        output[idx] = {
            "submission": sub, "trial": path.name, "scored_case_key": trial["case_key"],
            "revision_candidates": "".join(revisions), "fingerprint": fp,
            "engine_commit": run["nika_git_commit"], "archived_output_cap": run.get("max_tokens"),
            "model": run["model"], "backend": run["backend"],
            "score_status": trial["score_status"], **trial["metrics"],
        }
    assert len(output) == 255
    return output


def percentile(a, q):
    i = (len(a) - 1) * q
    down = int(i)
    return a[down] + (a[min(down+1, len(a)-1)]-a[down])*(i-down)


def bootstrap(deltas, seed=20261121):
    rng = random.Random(seed)
    n = len(deltas)
    means = sorted(sum(rng.choices(deltas, k=n))/n for i in range(10000))
    return percentile(means, .025), percentile(means, .975)


def main():
    cohorts, task_rows, paired, selected, metadata = [], [], [], {}, []
    for model, submissions in MODELS.items():
        cc, *others = submissions
        indexes = {sub: index(sub) for sub in submissions}
        for i, (sub, trials) in enumerate(indexes.items()):
            identity_path = SCORES / ALIASES.get(sub, sub) / "results/identity.yaml"
            identity = yaml.safe_load(identity_path.read_text())["run"]
            assert identity["max_steps"] == 100 and identity["case_timeout_sec"] == CAPS[model][1], sub
            assert {r["archived_output_cap"] for r in trials.values()} == {CAPS[model][2][i]}, sub
            assert all(r["revision_candidates"] for r in trials.values()), sub
            for (revision, engine), n in sorted(Counter(
                (r["revision_candidates"], r["engine_commit"]) for r in trials.values()
            ).items()):
                metadata.append({"submission": sub, "compatible_revisions": revision,
                                 "engine_commit": engine, "archived_trials": n,
                                 "output_cap": CAPS[model][2][i], "max_steps": 100,
                                 "agent_timeout": CAPS[model][0], "case_timeout": CAPS[model][1],
                                 "timeout_source": str(identity_path), "archive_readme": str(TRAJ/sub/"README.md")})
        for i, sub in enumerate(others, 1):
            a, b = indexes[cc], indexes[sub]
            joined = sorted(a.keys() & b.keys())
            groups = {}
            excluded = Counter()
            for idx in joined:
                x, y = a[idx], b[idx]
                assert x["model"] == y["model"] and x["backend"] == y["backend"], (sub,idx)
                if not set(x["revision_candidates"]) & set(y["revision_candidates"]):
                    excluded["truth_revision_disagreement"] += 1
                    continue
                groups.setdefault(idx[:2], []).append((x,y))
            diff_cap = CAPS[model][2][0] != CAPS[model][2][i]
            harness = "Codex" if "codex" in sub else "ReAct"
            scope = "Gemma revisions differ outside matched tasks" if model == "Gemma-4-31B" else "same matched fingerprint"
            if diff_cap:
                scope += "; different or unset output cap"
            if model == "TelecomGPT-R1":
                scope += "; ReAct serving context changed"
            compare = f"{model}/{harness}-minus-CC"
            deltas = []
            for key, matches in sorted(groups.items()):
                a_scores = [x["rca_f1"] for x,y in matches]
                b_scores = [y["rca_f1"] for x,y in matches]
                delta = statistics.mean(b_scores)-statistics.mean(a_scores)
                deltas.append(delta)
                task_rows.append({
                    "comparison": compare, "task": matches[0][0]["scored_case_key"],
                    "left_rca_f1": statistics.mean(a_scores), "right_rca_f1": statistics.mean(b_scores),
                    "delta": delta, "trial_pairs": len(matches), "fingerprint": key[0],
                })
                for x, y in matches:
                    paired.append({
                        "comparison": compare, "left_submission": cc, "right_submission": sub,
                        "left_trial": x["trial"], "right_trial": y["trial"], "task": x["scored_case_key"],
                        "left_rca_f1": x["rca_f1"], "right_rca_f1": y["rca_f1"],
                        "delta": y["rca_f1"]-x["rca_f1"],
                    })
                    for rec in (x,y):
                        selected[rec["submission"], rec["trial"]] = rec
            low, high = bootstrap(deltas)
            cohorts.append({
                "comparison": compare, "left_submission": cc, "right_submission": sub,
                "matched_tasks": len(groups), "trial_pairs": sum(len(x) for x in groups.values()),
                "left_unmatched_trials": len(a)-sum(len(x) for x in groups.values()),
                "right_unmatched_trials": len(b)-sum(len(x) for x in groups.values()),
                "max_steps_both": 100, "agent_timeout_both": CAPS[model][0],
                "case_timeout_both": CAPS[model][1], "left_max_output": CAPS[model][2][0],
                "right_max_output": CAPS[model][2][i], "output_cap_matched": int(not diff_cap),
                "same_engine_trial_pairs": sum(x["engine_commit"] == y["engine_commit"]
                                               for matches in groups.values() for x,y in matches),
                "mean_delta": statistics.mean(deltas), "ci_low": low, "ci_high": high,
                "comparison_scope": scope,
            })
    write_csv(OUT/"rca_pairs.csv", list(paired[0]), paired)
    write_csv(OUT/"rca_tasks.csv", list(task_rows[0]), task_rows)
    write_csv(OUT/"rca_summary.csv", list(cohorts[0]), cohorts)
    records = list(selected.values())
    write_csv(OUT/"trial_inventory.csv", list(dict.fromkeys(k for r in records for k in r)), records)
    write_csv(OUT/"config_provenance.csv", list(metadata[0]), metadata)
    qwen36_triad(task_rows)
    print(len(cohorts), "contrasts", len(records), "retained unique trials")


def qwen36_triad(task_rows):
    react, codex = ({r["fingerprint"]:r for r in task_rows if r["comparison"] == f"Qwen3.6/{h}-minus-CC"}
                    for h in ("ReAct", "Codex"))
    assert react.keys() == codex.keys()
    triad = []
    for key, r in react.items():
        c = codex[key]
        assert c["trial_pairs"] == r["trial_pairs"] and c["left_rca_f1"] == r["left_rca_f1"]
        triad.append({"task": r["task"], "fingerprint": key, "trial_triples": r["trial_pairs"],
                      "cc_rca_f1": r["left_rca_f1"], "react_rca_f1": r["right_rca_f1"],
                      "codex_rca_f1": c["right_rca_f1"], "react_minus_cc": r["delta"],
                      "codex_minus_cc": c["delta"], "codex_minus_react": c["right_rca_f1"]-r["right_rca_f1"]})
    write_csv(OUT/"qwen36_triad.csv", list(triad[0]), triad)


if __name__ == "__main__":
    main()
