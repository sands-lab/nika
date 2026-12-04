"""Run the native Abilene IS-IS variants under the RQ1 v2 protocol."""

import argparse
import json
import multiprocessing
import shutil
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from . import isis_identity, metrics, run, v2, validator
from .clos_supplement import status
from .specs import configuration_paths, environment, incident_endpoints
from .v2_specs import isp_variant, model_prompt
from .v2_summary import export

SOURCE = "ad02e7ee905ff15d397e7ebe84b2a312b42f1f40"
RESERVATIONS = {"routeros": 17, "iosxr": 41}
FLOOR = 20
ROUTEROS = "isp-isis-routeros"


def prepare(root, stage):
    original = ScenarioExperiment.model_validate_json(
        (root / "full/isp-isis-frr/spec.json").read_text()
    )
    reference = resolve_routing_requirements(original, environment(original))
    inventory, entries = {}, {}
    for platform, budget in RESERVATIONS.items():
        key = f"isp-isis-{platform}"
        spec = isp_variant(
            original.scenario, "isis", "none", platform=platform
        ).model_copy(
            update={"convergence_timeout_sec": original.convergence_timeout_sec}
        )
        env = environment(spec)
        contract = resolve_routing_requirements(spec, env)
        outage = incident_endpoints(env, spec.incidents[0])
        assert {name for name, _ in outage} == {"atlam5", "atlang"}
        for (_, expected), (_, actual) in zip(
            metrics.scopes(reference), metrics.scopes(contract), strict=True
        ):
            assert sorted(map(comparable, expected.intents)) == sorted(
                map(comparable, actual.intents)
            )
        paths = configuration_paths(env)
        prompt = model_prompt(spec, env)
        assert len(env.plan.nodes) == len(paths) == len(env.traffic.hosts) == 12
        assert len(env.plan.links) == 15
        directory = stage / key
        directory.mkdir(exist_ok=True)
        (directory / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
        run.write_json(directory / "prompt.json", prompt)
        inventory[key] = {
            "block": "F",
            "platform": platform,
            "scale": "small",
            "protocol": "IS-IS",
            "nodes": len(prompt["nodes"]),
            "routers": len(paths),
            "slot": "large",
            "reserve_gib": budget,
            "consistent_egress": False,
            "retry_startup_deadline": True,
            "convergence_timeout_sec": spec.convergence_timeout_sec,
            "synthesis_backend": validator.synthesis_backend(spec, env),
            "nika_commit": SOURCE,
            **{
                f"{item}_sha256": sha256(
                    (directory / f"{item}.json").read_bytes()
                ).hexdigest()
                for item in ("spec", "prompt")
            },
        }
        entries[key] = spec
    run.write_json(stage / "inventory.json", inventory)
    return entries, inventory


def comparable(intent):
    """Compare predicate semantics independently of deployment port numbering."""
    data = intent.model_dump(mode="json", exclude={"id"})
    if adjacency := data.get("adjacency"):
        for port in ("local_interface", "remote_interface"):
            adjacency.pop(port)
    return json.dumps(data, sort_keys=True)


class IsisExperiment(v2.Experiment):
    def round_passes(self, out, result, spec, configs):
        if spec.routing_model != "routeros-isp":
            return super().round_passes(out, result, spec, configs)
        resolved = resolve_routing_requirements(spec, environment(spec))
        behavior = isis_identity.review(out, result, resolved, configs)
        return metrics.live_pass(behavior["public_behavior"])

    def round_feedback(self, out, result, resolved):
        return reviewed_feedback(out, result, resolved)


def reviewed_feedback(out, result, resolved):
    feedback = metrics.feedback(out, result, resolved)
    if (out / "behavior.json").is_file():
        feedback = isis_identity.feedback_failures(
            feedback, v2.read_json(out / "behavior.json")
        )
    return metrics.redact_feedback(feedback)


def end_state(receipt, result):
    sidecar = receipt.parent / "behavior.json"
    if sidecar.is_file():
        return v2.read_json(sidecar)["public_behavior"]
    return result


def export_behavior(stage):
    pairs = []
    for system in ("netdojo", "opus", "gpt"):
        rounds = []
        for receipt in sorted((stage / ROUTEROS / system).glob("round-*/result.json")):
            result = v2.read_json(receipt)
            if result["status"] != "evaluated":
                continue
            sidecar = receipt.parent / "behavior.json"
            review = v2.read_json(sidecar)
            rounds.append(
                {
                    "round": result["round"],
                    "released": review["released"],
                    "public_behavior": review["public_behavior"],
                    "raw_receipt": str(receipt.relative_to(stage)),
                    "behavior_receipt": str(sidecar.relative_to(stage)),
                }
            )
        first = {
            view: next((r["round"] for r in rounds if metrics.live_pass(r[view])), None)
            for view in ("released", "public_behavior")
        }
        pairs.append(
            {
                "variant": ROUTEROS,
                "system": system,
                "first_pass_round": first,
                "released_right_censored_at_public_pass": first["released"] is None
                and first["public_behavior"] is not None,
                "rounds": rounds,
            }
        )
    run.write_json(stage / "behavior-trajectories.json", pairs)


def audit_rounds(stage, key, spec, platform):
    resolved = resolve_routing_requirements(spec, environment(spec))
    audit = {}
    for system in ("netdojo", "opus", "gpt"):
        previous, prior_configs, previous_end = None, None, None
        outcomes = []
        for receipt in sorted((stage / key / system).glob("round-*/result.json")):
            result = v2.read_json(receipt)
            assert result["variant"] == key and result["system"] == system
            assert result["round"] == len(outcomes)
            assert previous_end is None or not metrics.live_pass(previous_end)
            configs = v2.configured_files(receipt.parent)
            assert result["config_sha256"] == {
                node: sha256(config.encode()).hexdigest()
                for node, config in configs.items()
            }
            measured = metrics.trajectory(
                receipt.parent, result, resolved, configs, 12, previous, prior_configs
            )
            assert all(result[field] == value for field, value in measured.items())
            if result["L1"] == "passed":
                startup = v2.read_json(receipt.parent / "startup.json")
                assert startup == {"status": "passed", "startup_ok_routers": 12}
                for label, contract in metrics.scopes(resolved):
                    rows = v2.read_json(receipt.parent / f"runtime-{label}.json")
                    assert {row["intent"] for row in rows["results"]} == {
                        intent.id for intent in contract.intents
                    }
                assert (result["L2"] == "passed") == (
                    measured["reachability_pct"] == 100
                )
                assert (result["L3"] == "passed") == (measured["intent_pct"] == 100)
            if previous is not None:
                feedback = receipt.parent / "feedback.json"
                before = receipt.parent.parent / f"round-{result['round'] - 1}"
                expected = reviewed_feedback(before, previous, resolved)
                assert feedback.read_text() == expected
            if platform == "routeros":
                isis_identity.review(receipt.parent, result, resolved, configs)
            behavior = end_state(receipt, result)
            outcomes.append(
                {
                    "round": result["round"],
                    "L1": result["L1"],
                    "L2": result["L2"],
                    "L3": result["L3"],
                    "batfish": result["batfish"],
                    "intent_passed": result["intent_passed"],
                    "intent_total": result["intent_total"],
                    "public_behavior": {
                        field: behavior[field]
                        for field in ("L1", "L2", "L3", "intent_passed", "intent_total")
                    },
                    "receipt": str(receipt.relative_to(stage)),
                }
            )
            previous, prior_configs, previous_end = result, configs, behavior
        assert previous is not None and previous["status"] == "evaluated"
        if system == "netdojo":
            assert len(outcomes) == 1 and v2.passing_baseline(previous, platform)
        else:
            assert (
                metrics.live_pass(previous_end) or previous["round"] == v2.MAX_REPAIRS
            )
        audit[system] = outcomes
    for lab in (stage / key).rglob("lab.json"):
        assert v2.read_json(lab)["name"].startswith("rq1is")
        assert not any(v2.owned_resources(lab))
    run.write_json(stage / f"{key}-audit.json", audit)
    return audit


def prefetch_opus(stage, progress):
    """Generate the gated initial candidate independently of live lab admission."""
    inventory = v2.read_json(stage / "inventory.json")
    metadata = inventory[ROUTEROS]
    raw = stage / ROUTEROS
    baseline = v2.read_json(raw / "netdojo/round-0/result.json")
    assert v2.passing_baseline(baseline, "routeros")
    assert baseline["spec_sha256"] == metadata["spec_sha256"]
    reset = v2.read_json(stage / "opus-rate-limit.json")["reset_at_utc"]
    assert datetime.now(UTC) >= datetime.fromisoformat(reset)
    current = raw / "opus/round-0/result.json"
    if current.is_file() and v2.read_json(current)["status"] == "evaluated":
        return
    prompt = (raw / "prompt.json").read_bytes()
    assert sha256(prompt).hexdigest() == metadata["prompt_sha256"]
    expected = {
        node["output_file"]
        for node in json.loads(prompt)["nodes"].values()
        if "output_file" in node
    }
    out = stage / "opus-prefetch"
    out.mkdir(exist_ok=True)
    if (out / "candidate.json").is_file():
        return
    experiment = v2.Experiment(stage, inventory, None, None, None, None)
    started_at, started = v2.now(), time.monotonic()
    status(
        progress,
        "Opus Round 0 started isolated candidate generation after provider reset. Live admission is separate.",
    )
    configs, error = experiment.generate("opus", prompt, expected, None, None, out)
    experiment.save_configs(out, configs)
    run.write_json(
        out / "candidate.json",
        {
            "started_at": started_at,
            "finished_at": v2.now(),
            "llm_wall_s": time.monotonic() - started,
            "candidate_files_error": error,
            "spec_sha256": metadata["spec_sha256"],
            "prompt_sha256": metadata["prompt_sha256"],
            "config_sha256": {
                node: sha256(config.encode()).hexdigest()
                for node, config in configs.items()
            },
        },
    )
    status(
        progress,
        "Opus Round 0 candidate and file checks recorded before live admission.",
    )


def adopt_prefetch(stage, inventory):
    prefetch = stage / "opus-prefetch"
    if not (prefetch / "candidate.json").is_file():
        return
    system = stage / ROUTEROS / "opus"
    out = system / "round-0"
    result = out / "result.json"
    if result.is_file() and v2.read_json(result)["status"] == "evaluated":
        return
    candidate = v2.read_json(prefetch / "candidate.json")
    metadata = inventory[ROUTEROS]
    for field in ("spec_sha256", "prompt_sha256"):
        assert candidate[field] == metadata[field]
    assert candidate["config_sha256"] == {
        node: sha256(config.encode()).hexdigest()
        for node, config in v2.configured_files(prefetch).items()
    }
    if out.exists():
        archive = system / "interrupted"
        archive.mkdir(exist_ok=True)
        out.rename(archive / f"round-0-rate-limit-{uuid4().hex[:10]}")
    shutil.copytree(prefetch, out)


def compare(stage, key, spec, inventory, progress):
    platform = inventory[key]["platform"]
    service = (
        run.batfish_service() if platform == "iosxr" else nullcontext((None, None))
    )
    with (
        service as (batfish, namespace),
        ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")
        ) as workers,
        ThreadPoolExecutor(max_workers=1) as static,
        ThreadPoolExecutor(max_workers=2) as models,
    ):
        if namespace:
            run.write_json(stage / "batfish-namespace.json", {"namespace": namespace})
        experiment = IsisExperiment(
            stage,
            inventory,
            v2.LabScheduler(workers, floor=FLOOR, prefix="rq1is"),
            static,
            batfish._client._session.port_v2 if batfish else None,
            namespace,
        )
        result = experiment.baseline(key, spec, retry=True)
        status(
            progress,
            f"{key} NetDojo gate "
            + "/".join(result[f] for f in ("L1", "L2", "L3", "batfish"))
            + f". {result.get('intent_passed', 0)}/{result.get('intent_total', 0)} live predicates.",
        )
        export(stage)
        if not v2.passing_baseline(result, platform):
            return False
        jobs = {}
        reset_path = stage / "opus-rate-limit.json"
        incomplete = False
        for model in ("gpt", "opus"):
            if model == "opus" and reset_path.is_file():
                reset = v2.read_json(reset_path).get("reset_at_utc")
                if reset and datetime.now(UTC) < datetime.fromisoformat(reset):
                    status(progress, f"{key} opus stays deferred until {reset}.")
                    incomplete = True
                    continue
            if model == "opus" and reset_path.is_file():
                if key == ROUTEROS:
                    adopt_prefetch(stage, inventory)
                receipts = sorted((stage / key / model).glob("round-*/result.json"))
                if receipts:
                    previous = v2.read_json(receipts[-1])
                    if previous[
                        "status"
                    ] == "error" and "subscription rate limit" in previous.get(
                        "error", ""
                    ):
                        receipts[-1].rename(
                            receipts[-1].with_name("interrupted-result.json")
                        )
                        status(
                            progress,
                            f"{key} opus resumes Round {previous['round']} after provider reset.",
                        )
            jobs[models.submit(experiment.compare, key, spec, model)] = model
        for future in as_completed(jobs):
            future.result()
            model = jobs[future]
            receipt = sorted((stage / key / model).glob("round-*/result.json"))[-1]
            end = v2.read_json(receipt)
            if metrics.live_pass(end_state(receipt, end)):
                outcome = f"first public-behavior pass (released L3 {end['L3']})"
            elif end["status"] == "evaluated":
                outcome = "repair budget exhausted"
            else:
                outcome = f"infrastructure error ({end.get('error') or end.get('runtime_error')})"
                incomplete = True
            status(progress, f"{key} {model}: {outcome} in Round {end['round']}.")
            export(stage)
        if incomplete:
            return None
    audit_rounds(stage, key, spec, platform)
    if key == ROUTEROS:
        export_behavior(stage)
    status(progress, f"{key} independently audited. Results remain in the supplement.")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "prefetch-opus"))
    parser.add_argument("--root", type=Path, default=v2.DEFAULT_ROOT)
    args = parser.parse_args()
    import nika

    source = Path(nika.__file__).resolve().parents[2]
    commit = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    if commit != SOURCE:
        parser.error(f"Use NIKA release source {SOURCE}")
    root = args.root
    stage = root / "isis-supplement"
    stage.mkdir(exist_ok=True)
    progress = root / "v2-isis-STATUS.md"
    if args.action == "prefetch-opus":
        prefetch_opus(stage, progress)
        return
    entries, inventory = prepare(root, stage)
    if args.action == "prepare":
        return
    with run.live_slot():
        for key, spec in entries.items():
            metadata = inventory[key]
            available, required = v2.available_gib(), FLOOR + metadata["reserve_gib"]
            if available < required and metadata["platform"] == "iosxr":
                reason = (
                    f"MemAvailable {available:.2f} GiB, required {required:.2f} GiB "
                    f"including the {FLOOR} GiB floor. Short by {required - available:.2f} GiB."
                )
                status(progress, f"{key} blocked before lab admission. {reason}")
                run.write_json(
                    stage / "iosxr-admission.json",
                    {
                        "sampled_at": v2.now(),
                        "available_gib": available,
                        "required_gib": required,
                        "status": "blocked",
                        "reason": reason,
                    },
                )
                break
            status(
                progress,
                f"{key} baseline lane prepared. MemAvailable {available:.2f} GiB.",
            )
            completed = compare(stage, key, spec, inventory, progress)
            if completed is None:
                status(progress, f"{key} remains in staging pending model completion.")
                break
            if not completed:
                status(progress, f"{key} stopped at the NetDojo gate.")


if __name__ == "__main__":
    main()
