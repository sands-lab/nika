"""Validate one-time v2 infrastructure retries against their original receipts."""

import hashlib
import json
import sys
from pathlib import Path


def addition_trial_path(config_results, trial_id):
    original = config_results / "full-addition" / "trials" / trial_id
    if config_results.name != "qwen38_claude":
        return original
    h200 = config_results / "full-addition-h200x1" / "trials" / trial_id
    if original.exists() and h200.exists():
        raise ValueError(f"Duplicate first attempts for {trial_id}")
    return h200 if h200.exists() else original


def is_egress_failure(trial):
    receipt = trial / "run.json"
    if not receipt.is_file():
        return False
    run = json.loads(receipt.read_text())
    if (
        run.get("outcome") != "infra_failed"
        or run.get("score_status") != "infra_error"
        or "the sandbox service does not enforce egress isolation"
        not in (run.get("agent_error") or "")
    ):
        return False
    trace = trial / "model_calls.jsonl"
    if trace.is_file():
        with trace.open() as stream:
            return not any(
                json.loads(line).get("llm_request") for line in stream if line.strip()
            )
    return True


def is_preemption_failure(trial):
    manifest = Path(__file__).resolve().parents[1] / "results/lanes/v2-preemption-retries.json"
    if not manifest.is_file() or trial.parent.parent.parent.name != "qwen38_claude":
        return False
    approved = json.loads(manifest.read_text())
    entry = approved["trials"].get(trial.name)
    if entry is None:
        return False
    original = (trial / "run.json").read_bytes()
    if hashlib.sha256(original).hexdigest() != entry["run_sha256"]:
        raise ValueError(f"Preemption evidence no longer matches {trial.name}")
    return True


def is_retryable_infra_failure(trial):
    return is_egress_failure(trial) or is_preemption_failure(trial)


if __name__ == "__main__":
    try:
        eligible = is_retryable_infra_failure(Path(sys.argv[1]))
    except (OSError, ValueError):
        raise SystemExit(2) from None
    raise SystemExit(0 if eligible else 1)
