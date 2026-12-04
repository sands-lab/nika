"""Execute the missing RQ1 cells against the original Small contracts."""

import argparse
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from hashlib import sha256

import yaml
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from . import run, v2, validator
from .mixed_enterprise import NETWORK_INSTANCE, NEXT_HOPS, OSPF, STATIC
from .specs import configuration_paths, environment
from .v2_specs import model_prompt
from .v2_summary import export

ROOT = v2.DEFAULT_ROOT
STAGE = ROOT / "fill-six-supplement"


@dataclass(frozen=True)
class Variant:
    donor: str
    platform: str
    reserve_gib: float


VARIANTS = {
    "enterprise-srl": Variant("enterprise-iosxr", "nokia_srlinux", 8.75),
    "campus-sonic": Variant("campus-iosxr", "sonic", 7.70),
    "campus-srl": Variant("campus-iosxr", "nokia_srlinux", 11.00),
}


def status(message):
    with (ROOT / "v2-fill-six-STATUS.md").open("a") as out:
        out.write(f"\n- {v2.now()} {message}\n")


def prepare(key):
    entry = VARIANTS[key]
    source = ROOT / "full" / entry.donor / "spec.json"
    donor = ScenarioExperiment.model_validate_json(source.read_text())
    spec = donor.model_copy(
        update={
            "deployment": donor.deployment.model_copy(
                update={"backend": "containerlab", "device_profile": entry.platform}
            )
        }
    )
    env = environment(spec)
    reference = environment(donor)
    assert env._topology_segments() == reference._topology_segments()
    original = resolve_routing_requirements(donor, reference)
    current = resolve_routing_requirements(spec, env)
    assert original.healthy == current.healthy
    assert original.runtime_requirements == current.runtime_requirements
    assert original.incidents == current.incidents
    directory = STAGE / key
    directory.mkdir(exist_ok=True)
    (directory / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
    prompt = model_prompt(spec, env)
    run.write_json(directory / "prompt.json", prompt)
    run.write_json(
        directory / "input-audit.json",
        {
            "published_source": str(source),
            "published_source_sha256": sha256(source.read_bytes()).hexdigest(),
            "logical_topology_equal": True,
            "resolved_contract_equal": True,
            "router_roles": env.router_roles(),
            "native_platform_nodes": list(env.providers),
            "routes_in_model_prompt_come_from_fixed_linux_roles_only": True,
            "release_commit": (STAGE / "release-commit.txt").read_text().strip(),
        },
    )
    inventory_path = STAGE / "inventory.json"
    inventory = v2.read_json(inventory_path) if inventory_path.exists() else {}
    inventory[key] = {
        "block": "F",
        "platform": entry.platform,
        "scale": "small",
        "protocol": "OSPF" if key.startswith("campus-") else "WireGuard+eBGP",
        "nodes": len(prompt["nodes"]),
        "routers": len(configuration_paths(env)),
        "slot": "native-medium",
        "reserve_gib": entry.reserve_gib,
        "retry_startup_deadline": True,
        "consistent_egress": False,
        "convergence_timeout_sec": spec.convergence_timeout_sec,
        "synthesis_backend": validator.synthesis_backend(spec, env),
        **{
            f"{file}_sha256": sha256(
                (directory / f"{file}.json").read_bytes()
            ).hexdigest()
            for file in ("spec", "prompt")
        },
    }
    run.write_json(inventory_path, inventory)
    return spec, inventory


def control(experiment, key, spec):
    directory = STAGE / key / "negative-control"
    if (directory / "result.json").exists():
        return
    directory.mkdir(exist_ok=True)
    configs = v2.configured_files(STAGE / key / "netdojo" / "round-0")
    expected = mutate_control(key, configs)
    experiment.save_configs(directory, configs)
    result = experiment.validate(
        key, spec.model_copy(update={"convergence_timeout_sec": 30}), configs, directory
    )
    receipt = directory / "runtime-healthy.json"
    failed = (
        [
            item["intent"]
            for item in v2.read_json(receipt)["results"]
            if item["status"] == "failed"
        ]
        if receipt.exists()
        else []
    )
    result.update(
        expected_failure=expected,
        observed_failed_ids=failed,
        control_passed=result["L1"] == "passed" and expected in failed,
    )
    run.write_json(directory / "result.json", result)
    status(
        f"{key} native-router negative control. Rejected as expected: {result['control_passed']}. Receipt `fill-six-supplement/{key}/negative-control/result.json`."
    )


def mutate_control(key, configs):
    if key == "enterprise-srl":
        node = "isp1_core"
        doc = yaml.safe_load(configs[node])
        (instance,) = doc[NETWORK_INSTANCE]
        instance[NEXT_HOPS]["group"].append(
            {"name": "experiment-discard", "admin-state": "enable", "blackhole": {}}
        )
        instance[STATIC]["route"].append(
            {
                "prefix": "100.64.0.1/32",
                "admin-state": "enable",
                "next-hop-group": "experiment-discard",
            }
        )
        expected = "reach.primary.br1.hq"
    elif key == "campus-srl":
        node = "router_core_1"
        doc = yaml.safe_load(configs[node])
        (instance,) = doc[NETWORK_INSTANCE]
        (process,) = instance["protocols"][OSPF]["instance"]
        area = next(area for area in process["area"] if area["area-id"] == "0.0.0.1")
        area["area-id"] = "0.0.0.2"
        expected = "adj.router_core_1.router_dist_1_1"
    else:
        node = "router_core_1"
        old = " ip ospf area 0.0.0.1\n"
        if configs[node].count(old) != 1:
            raise ValueError(
                "Cannot bind the Campus negative control to its native access-area port"
            )
        configs[node] = configs[node].replace(old, " ip ospf area 0.0.0.2\n")
        return "adj.router_core_1.router_dist_1_1"
    configs[node] = yaml.safe_dump(doc, sort_keys=False)
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("variant", choices=sorted(VARIANTS))
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    key = args.variant
    spec, inventory = prepare(key)
    if args.action == "prepare":
        return
    with (
        run.live_slot(),
        run.batfish_service() as (verifier, namespace),
        ProcessPoolExecutor(
            max_workers=2, mp_context=multiprocessing.get_context("spawn")
        ) as workers,
        ThreadPoolExecutor(max_workers=1) as static,
        ThreadPoolExecutor(max_workers=3) as models,
    ):
        port = verifier._client._session.port_v2
        scheduler = v2.LabScheduler(workers, floor=20, prefix="rq1fs")
        experiment = v2.Experiment(STAGE, inventory, scheduler, static, port, namespace)
        baseline = experiment.baseline(key, spec, retry=True)
        statuses = " / ".join(baseline[k] for k in ("L1", "L2", "L3", "batfish"))
        status(
            f"{key} NetDojo Round 0. L1/L2/L3/Batfish {statuses}. Receipt `fill-six-supplement/{key}/netdojo/round-0/result.json`."
        )
        export(STAGE)
        if not v2.passing_baseline(baseline, inventory[key]["platform"]):
            raise SystemExit(2)
        if args.baseline_only:
            return
        jobs = {
            models.submit(experiment.compare, key, spec, model): model
            for model in v2.MODELS
        }
        negative = models.submit(control, experiment, key, spec)
        for done in as_completed(jobs):
            done.result()
            model = jobs[done]
            rounds = sorted((STAGE / key / model).glob("round-*/result.json"))
            latest = v2.read_json(rounds[-1])
            statuses = " / ".join(latest[k] for k in ("L1", "L2", "L3", "batfish"))
            status(
                f"{key} {model} {rounds[-1].parent.name}. L1/L2/L3/Batfish {statuses}. Receipt `{rounds[-1].relative_to(ROOT)}`."
            )
            export(STAGE)
        negative.result()


if __name__ == "__main__":
    main()
