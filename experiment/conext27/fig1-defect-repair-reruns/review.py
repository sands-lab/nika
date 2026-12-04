"""Check WP3b attack-case trials against the README result checks: review.py <result-dir> [trial-id...]."""

import json
from pathlib import Path
import re
import sys

LABELS = {
    "sdn_l3_clos__web_dos_attack__hb8cb4f83387a": ("web_dos_attack", "node/web_2"),
    "sdn_l3_clos__arp_cache_poiso__hb377eed72e6e": ("arp_cache_poisoning", "node/client_10_1"),
}
COMMITS = {
    "opus-original": "dba357b3c0c6585f68d059a531c12619f8e9b3b3",
    "opus-repaired": "543fcae713ea58f3c3021ac6a5f74333a180cad1",
    "codex-repaired": "543fcae713ea58f3c3021ac6a5f74333a180cad1",
    "qwen-repaired": "543fcae713ea58f3c3021ac6a5f74333a180cad1",
}
MODELS = {
    "opus-original": "claude-opus-5-5",
    "opus-repaired": "claude-opus-5-5",
    "codex-repaired": "gpt-6.1-sol",
    "qwen-repaired": "Qwen3.8-27B-FP8-conext-262k",
}


def rows(path):
    if not path.is_file():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def review(config, trial):
    run = json.loads((trial / "run.json").read_text())
    case = run["case_key"]
    fault, resource = LABELS[case]
    r = {"trial": trial.name, "outcome": run.get("outcome"), "score_status": run.get("score_status")}
    model = run.get("model")
    if config == "qwen-repaired" and isinstance(model, str):
        model = model.rsplit("/", 1)[-1]
    checks = {
        "release": run.get("benchmark_version") == "0.2.0" and run.get("benchmark_split") == "test",
        "commit": run.get("nika_git_commit") == COMMITS[config],
        "model": model == MODELS[config],
        "backend_kathara": run.get("backend") == "kathara",
    }
    r["sandbox"] = run.get("sandbox_backend")
    events = rows(trial / "nika.jsonl")
    names = [e.get("event") for e in events]
    phases = {e.get("data", {}).get("phase") for e in events
              if e.get("event") == "fault_presence_recheck" and e.get("data", {}).get("result") == "present"}
    checks["env_verify"] = any(e.get("event") == "env_verify" and "passed" in e.get("message", "") for e in events)
    checks["injected"] = "failure_injected" in names and "failure_verified" in names
    checks["present_all_phases"] = {"post_inject", "during_agent", "before_cleanup"} <= phases
    r["present_phases"] = sorted(p for p in phases if p)
    truth = json.loads((trial / "ground_truth.json").read_text())
    rc = truth["root_causes"]
    checks["ground_truth"] = (truth["is_anomaly"] is True and len(rc) == 1
                              and rc[0]["fault_type"] == fault and rc[0]["resource_id"] == resource)
    metrics = trial / "eval_metrics.json"
    if metrics.is_file():
        m = json.loads(metrics.read_text())
        r.update(rca_f1=m.get("rca_f1"), detection=m.get("detection_score"),
                 steps=m.get("steps"), tool_calls=m.get("tool_calls"))
        checks["steps_le_100"] = isinstance(m.get("steps"), int) and m["steps"] <= 100
    sub = trial / "submission.json"
    if sub.is_file():
        s = json.loads(sub.read_text())
        r["submitted"] = [(c.get("fault_type"), c.get("resource_id") or (c.get("resource") or {}).get("id"))
                          for c in s.get("root_causes", [])]
    msgs = (trial / "messages.jsonl").read_text() if (trial / "messages.jsonl").is_file() else ""
    r["messages_bytes"] = len(msgs)
    checks["trajectory"] = len(msgs) > 0
    checks["no_429_or_auth_error"] = not re.search(
        r'"api_error_status": ?(401|403|429)|authentication_failed|rate_limit_error|HTTP 429', msgs)
    r["checks"] = checks
    r["all_ok"] = all(checks.values())
    return r


def main():
    root = Path(sys.argv[1])
    config = root.name
    job = json.loads((root / "run.json").read_text()) if (root / "run.json").is_file() else {}
    print(json.dumps({k: job.get(k) for k in ("version", "split", "official", "nika_git_commit", "nika_git_dirty",
                                             "agent_type", "llm_provider", "model", "reasoning_effort", "max_steps",
                                             "max_tokens", "agent_timeout_sec", "case_timeout_sec") if k in job}))
    wanted = sys.argv[2:]
    for trial in sorted((root / "trials").iterdir()):
        if wanted and trial.name not in wanted:
            continue
        print(json.dumps(review(config, trial)))


if __name__ == "__main__":
    main()
