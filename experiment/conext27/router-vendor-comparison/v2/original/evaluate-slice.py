"""Validate the completed WP2 matrix and run its three trials per selected task."""

import argparse
import hashlib
import hmac
import json
import os
import socket
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from v2_egress_failure import addition_trial_path, is_retryable_infra_failure

from nika.firecracker.image import (
    code_fingerprint,
    image_key,
    list_images,
    variant_for_row,
)
from nika.run_config.loader import (
    export_run_config_env,
    load_run_config,
    set_run_config,
)
from nika.utils.agent_config import apply_custom_provider_env, resolve_max_tokens
from nika.workflows.benchmark.load_config import load_benchmark_yaml
from nika.workflows.benchmark.trials import expand_trials, task_id_for_row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    configurations = {
        "gpt61_sol_codex": ("cli.codex", "openai", "gpt-6.1-sol", None),
        "opus55_claude": ("cli.claude", "anthropic", "claude-opus-5-5", 8192),
        "qwen38_claude": (
            "cli.claude",
            "custom",
            None,
            8192,
        ),
    }
    parser.add_argument("configuration", choices=configurations)
    parser.add_argument(
        "--stem",
        choices=("slice", "slice-confirmed", "slice-addition"),
        default="slice",
    )
    parser.add_argument("--run-config", type=Path)
    parser.add_argument("--trial", action="append", default=[])
    parser.add_argument("--infra-retry", action="store_true")
    parser.add_argument(
        "--run", action="store_true", help="Start the selected full run."
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    matrix = root / "configs" / f"{args.stem}.yaml"
    plan = json.loads((root / "configs" / f"{args.stem}.json").read_text())
    vendor_expansion = plan.get("inclusion_minimum_twins") == 2
    if args.infra_retry:
        assert len(args.trial) == 1
        if not vendor_expansion:
            retry_kinds = {"qwen38_claude": "qwen", "opus55_claude": "opus"}
            assert args.configuration in retry_kinds and args.stem == "slice"
            retry_kind = retry_kinds[args.configuration]
            approved = json.loads(
                (root / f"results/lanes/{retry_kind}-infra-retries.json").read_text()
            )
            assert approved["matrix_sha256"] == plan["matrix_sha256"]
            assert args.trial[0] in approved["trials"]
    if args.stem == "slice":
        assert json.loads((root / "admission/native-outcome.json").read_text())[
            "slice_plan_prepared"
        ]
    assert plan["release"] == "0.3.0" and plan["split"] == "dev"
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert plan["source"] == commit == "612dfa49d29e86e74d9e9775fa16799630730179"
    assert not subprocess.check_output(
        ["git", "status", "--porcelain"], text=True
    ).strip()
    assert hashlib.sha256(matrix.read_bytes()).hexdigest() == plan["matrix_sha256"]

    config_path = args.run_config or root / "configs" / f"{args.configuration}.yaml"
    export_run_config_env(str(config_path))
    cfg = load_run_config(config_path)
    set_run_config(cfg)
    apply_custom_provider_env(cfg)
    agent = cfg.agent
    assert agent.timeout_sec == 14400 and cfg.benchmark.case_timeout_sec == 15000
    assert (
        agent.max_steps == 100
        and agent.reasoning_effort == "medium"
        and agent.fixed_model
    )
    assert cfg.benchmark.retry_passes == 0 and cfg.benchmark.heavy_batch_size == 1
    assert (
        cfg.nika.execution.mode == "firecracker"
        and not cfg.nika.execution.firecracker.case_images
    )
    agent_type, provider, model, expected_cap = configurations[args.configuration]
    if provider == "custom":
        model = agent.model
        assert model.rsplit("/", 1)[-1] in {
            "Qwen3.8-27B-FP8",
            "Qwen3.8-27B-FP8-conext-262k",
        }
    assert (agent.type, agent.provider, agent.model) == (agent_type, provider, model)
    assert resolve_max_tokens(agent.type, config=cfg) == expected_cap

    rows = load_benchmark_yaml(matrix, include_metadata=True)
    tasks = {task_id_for_row(row): row for row in rows}
    assert len(rows) == len(tasks) and set(tasks) == set(plan["selection"])
    assert len({row["fault"] for row in plan["selection"].values()}) >= (
        1 if args.stem == "slice-addition" else 4
    )
    assert plan["trials_per_task"] == 3
    trials = expand_trials(rows, plan["trials_per_task"])
    assert (
        len({trial.trial_id for trial in trials})
        == len(trials)
        == plan["trials_per_config"]
    )
    trial_ids = {trial.trial_id for trial in trials}
    assert len(args.trial) == len(set(args.trial)) and set(args.trial) <= trial_ids
    config_results = root / "results" / args.configuration
    if args.infra_retry and vendor_expansion:
        assert args.stem == "slice-addition" and is_retryable_infra_failure(
            addition_trial_path(config_results, args.trial[0])
        )
    fingerprint = code_fingerprint()
    for task_id in tasks:
        restore = plan["selection"][task_id]["restore"]
        data = (root / restore["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == restore["sha256"]
        receipt = json.loads(data)
        assert receipt["key"] == restore["key"]
        assert receipt["verification"]["ready"] and task_id in receipt["task_ids"]
        assert receipt["guest_source_fingerprint"] == fingerprint

    print(
        json.dumps(
            {
                "configuration": args.configuration,
                "model": agent.model,
                "source": commit,
                "release": plan["release"],
                "split": plan["split"],
                "matrix_sha256": plan["matrix_sha256"],
                "config_sha256": hashlib.sha256(config_path.read_bytes()).hexdigest(),
                "rows": len(rows),
                "trials": len(trials),
                "effective_max_output_tokens": expected_cap,
            }
        ),
        flush=True,
    )
    if not args.run:
        return

    review = root / "results" / args.configuration / "pilot-review.json"
    assert json.loads(review.read_text())["passed"], args.configuration

    from nika.agents.provider_env import custom_model_context_window
    from nika.agents.sandbox.config import project_credentials_env_file
    from nika.agents.sandbox.model_proxy import resolve_model_upstream
    from nika.agents.sandbox.subscription import CHATGPT_CODEX_URL

    upstream = resolve_model_upstream(
        env_file=project_credentials_env_file(),
        agent_type=agent_type,
        provider=provider,
    )
    if provider == "custom":
        assert upstream.anthropic and not upstream.subscription
        context = custom_model_context_window(model)
        if context is None:
            print("Qwen endpoint metadata unavailable. No trial started.", flush=True)
            raise SystemExit(75)
        assert context == 262144, f"Unexpected Qwen context window: {context}"
    elif provider == "anthropic":
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
        assert upstream.anthropic and upstream.subscription and token
        assert isinstance(upstream.credential, str) and hmac.compare_digest(
            upstream.credential, token
        )
    else:
        assert upstream.subscription and upstream.url == CHATGPT_CODEX_URL

    selected = {trial.case_key for trial in trials if trial.trial_id in args.trial}
    selected = selected if args.trial else set(tasks)
    worker = socket.gethostname().split(".")[0] == "host-d"
    expected_keys = set()
    for task_id in selected:
        params = variant_for_row(tasks[task_id])
        key = image_key(params)
        if worker:
            assert args.trial and plan["selection"][task_id]["vendor"] != "iosxr"
        else:
            assert plan["selection"][task_id]["restore"]["key"] == key
        if worker or vendor_expansion:
            receipt_dir = "v2-bgp-receipts" if vendor_expansion else "worker-receipts"
            receipt = json.loads(
                (root / "firecracker" / receipt_dir / f"{key}.json").read_text()
            )
            assert receipt["key"] == key and receipt["commit"] == commit
            assert receipt["host"] == socket.gethostname()
            assert receipt["guest_source_fingerprint"] == fingerprint
            assert receipt["variant"] == params and task_id in receipt["task_ids"]
            assert receipt["verification"]["ready"] and not receipt.get("error")
        expected_keys.add(key)
    live_keys = {
        image["key"] for image in list_images() if image["ready"] and image["current"]
    }
    assert expected_keys <= live_keys
    result_name = "full-addition" if args.stem == "slice-addition" else "full"
    if args.infra_retry:
        result_name = (
            "full-addition-infra-retry-1" if vendor_expansion else "infra-retry-1"
        )
    result = config_results / result_name
    if result.exists() and not args.trial:
        raise SystemExit(f"Preserve the existing full-run result directory: {result}")
    if any((result / "trials" / trial_id).exists() for trial_id in args.trial):
        raise SystemExit(
            "Requested trial already has a result directory. Preserve the original attempt."
        )
    if result_name == "full-addition" and any(
        addition_trial_path(config_results, trial_id).exists()
        for trial_id in args.trial
    ):
        raise SystemExit("A first attempt already exists. Keep its original receipt.")

    from nika.workflows.benchmark import run as benchmark

    def require_verified_images(pending, *, max_parallel):
        # These images have a host-local restore receipt. The normal prebuild
        # path refreshes the base even when every snapshot is present.
        needed = {image_key(variant_for_row(trial.row)) for trial in pending}
        ready = {
            image["key"]
            for image in list_images()
            if image["ready"] and image["current"]
        }
        assert needed <= expected_keys & ready

    prebuild = (
        patch.object(benchmark, "prebuild_images", require_verified_images)
        if worker or vendor_expansion
        else nullcontext()
    )

    with prebuild:
        benchmark.run_benchmark_trials(
            str(matrix),
            agent.type,
            agent.provider,
            agent.model,
            agent.max_steps,
            benchmark_rows=rows,
            n_trials=plan["trials_per_task"],
            batch_size=cfg.benchmark.batch_size,
            heavy_batch_size=cfg.benchmark.heavy_batch_size,
            result_dir=str(result),
            resume=bool(args.trial),
            task_ids=args.trial or None,
            case_timeout=cfg.benchmark.case_timeout_sec,
            continue_on_error=True,
            retry_passes=0,
            release_meta={
                "benchmark_id": "nika-bench",
                "version": plan["release"],
                "split": plan["split"],
            },
            output_mode="agent",
            yes=True,
        )


if __name__ == "__main__":
    main()
