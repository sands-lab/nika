"""Run the two-tier Clos and commercial GEANT supplements independently."""

import argparse
import multiprocessing
import shutil
import subprocess
import time
from collections import Counter
from concurrent.futures import (
    FIRST_COMPLETED,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from . import metrics, run, v2, validator
from .published_clos.spec import build_routing_clos_experiment
from .specs import configuration_paths, environment
from .v2_specs import isp_variant, model_prompt
from .v2_summary import collect, export

SOURCE = v2.SONIC_SOURCE
LARGE_RESERVATION = {"isp-m-routeros": 29.75, "isp-m-srl": 40.5}
LABELS = {"netdojo": "NetDojo", "opus": "Claude Opus 5.5", "gpt": "GPT-6.1-sol"}


def status(path, message):
    with path.open("a") as stream:
        stream.write(f"- {v2.now()} {message}\n")


def variants(root, stage):
    reference = build_routing_clos_experiment("s")
    for suffix, platform in (
        ("frr", "frr"),
        ("routeros", "routeros"),
        ("srl", "nokia_srlinux"),
        ("sonic", "sonic"),
    ):
        backend = "containerlab" if suffix in {"srl", "sonic"} else "kathara"
        deployment = reference.deployment.model_copy(
            update={"device_profile": platform, "backend": backend}
        )
        incident = reference.incidents[0]
        interface = {"srl": "e1-4", "sonic": "eth4"}.get(suffix, incident.intf_name)
        yield (
            f"clos2-{suffix}",
            reference.model_copy(
                update={
                    "deployment": deployment,
                    "routing_model": "sonic"
                    if suffix == "sonic"
                    else reference.routing_model,
                    "incidents": (
                        incident.model_copy(update={"intf_name": interface}),
                    ),
                    "convergence_timeout_sec": 240,
                }
            ),
        )

    source = ScenarioExperiment.model_validate_json(
        (root / "full/isp-m-frr/spec.json").read_text()
    )
    proof = {}
    for suffix, platform in (("routeros", "routeros"), ("srl", "nokia_srlinux")):
        native = isp_variant("isp_geant", "ospf", "ebgp", platform=platform)
        env = environment(native)
        spec = source.model_copy(
            update={
                "deployment": native.deployment,
                "routing_model": native.routing_model,
                "incidents": (
                    source.incidents[0].model_copy(
                        update={
                            "intf_name": native.incidents[0].intf_name,
                        }
                    ),
                ),
                "convergence_timeout_sec": 420,
            }
        )
        ref = resolve_routing_requirements(source, environment(source))
        bound = resolve_routing_requirements(spec, env)
        for a, b in (
            (ref.healthy, bound.healthy),
            (ref.incidents[0].requirements, bound.incidents[0].requirements),
        ):
            assert a.intents == b.intents
        extras = set(i.id for i in native.healthy.intents) - set(
            i.id for i in source.healthy.intents
        )
        key = f"isp-m-{suffix}"
        proof[key] = {
            "routers": len(env.plan.nodes),
            "core_stubs": len(env.traffic.hosts),
            "native_customer_site": bool(env.bgp_plan.customer_site),
            "healthy_predicates": len(bound.healthy.intents),
            "outage_predicates": len(bound.incidents[0].requirements.intents),
            "extra_native_predicates_excluded_per_state": sorted(extras),
            "match_archived_frr_predicates": True,
        }
        yield key, spec
    run.write_json(stage / "geant-contract-audit.json", proof)


def prepare(root, stage, cancelled=()):
    specs = dict(variants(root, stage))
    inventory_path = stage / "inventory.json"
    previous = v2.read_json(inventory_path) if cancelled else {}
    inventory = {}
    for key, spec in specs.items():
        if key in cancelled:
            inventory[key] = previous[key]
            continue
        env = environment(spec)
        directory = stage / key
        directory.mkdir(exist_ok=True)
        (directory / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
        prompt = model_prompt(spec, env)
        if key.startswith("clos2-"):
            prompt["rack_endpoints"] = {
                node.name: {
                    "address": f"{node.ip}/24",
                    "role": node.role,
                    "leaf": f"leaf_{node.leaf_id}",
                }
                for node in env.model.endpoints
            }
        run.write_json(directory / "prompt.json", prompt)
        platform = spec.deployment.device_profile
        large = key in LARGE_RESERVATION
        routers = len(configuration_paths(env))
        nodes = len(prompt["nodes"])
        vendor_memory = {"frr": 0.25, "routeros": 1, "nokia_srlinux": 1.5, "sonic": 0.4}
        inventory[key] = {
            "block": "E",
            "platform": platform,
            "scale": "medium" if large else "small",
            "protocol": "OSPF+eBGP" if large else "eBGP (Clos)",
            "nodes": nodes,
            "routers": routers,
            "slot": "large" if large else "native-medium",
            "reserve_gib": LARGE_RESERVATION.get(
                key,
                round(
                    2 + vendor_memory[platform] * routers + 0.25 * (nodes - routers), 2
                ),
            ),
            "retry_startup_deadline": True,
            "consistent_egress": False,
            "convergence_timeout_sec": spec.convergence_timeout_sec,
            "synthesis_backend": validator.synthesis_backend(spec, env),
            "nika_commit": SOURCE,
            **{
                f"{file}_sha256": sha256(
                    (directory / f"{file}.json").read_bytes()
                ).hexdigest()
                for file in ("spec", "prompt")
            },
        }
    run.write_json(inventory_path, inventory)
    return specs, inventory


class Scheduler(v2.LabScheduler):
    def __init__(self, workers, progress, capacity, timeout):
        super().__init__(workers, floor=20, prefix="rq1c3")
        self.progress = progress
        self.capacity = capacity
        self.timeout = timeout
        saved = (
            v2.read_json(capacity)
            if capacity.is_file()
            else {"last_progress": time.time()}
        )
        run.write_json(capacity, saved)
        self.last_large_progress = time.monotonic() - (
            time.time() - saved["last_progress"]
        )
        self.last_wait_log = 0
        self.large_pending = Counter()

    def prioritize_large(self):
        return any(
            v2.available_gib() >= self.floor + reserve for reserve in self.large_pending
        )

    def eligible(self, kind, reserve=0.0):
        eligible = super().eligible(kind, reserve)
        if kind != "large":
            return eligible
        now = time.monotonic()
        if eligible:
            self.last_large_progress = now
            run.write_json(self.capacity, {"last_progress": time.time()})
        elif not self.active[kind]:
            available = v2.available_gib()
            wait = now - self.last_large_progress
            if wait >= self.timeout:
                raise RuntimeError(
                    "GEANT memory admission waited three hours without a large lab."
                )
            if now - self.last_wait_log >= 600:
                self.last_wait_log = now
                needed = ", ".join(
                    f"{self.floor + r:.2f}" for r in sorted(self.large_pending)
                )
                status(
                    self.progress,
                    f"GEANT waiting. MemAvailable {available:.2f} GiB. Pending admission thresholds {needed} GiB.",
                )
        return eligible

    def execute(self, metadata, spec, configs, out):
        if metadata["slot"] != "large":
            return super().execute(metadata, spec, configs, out)
        reserve = metadata["reserve_gib"]
        with self.condition:
            self.large_pending[reserve] += 1
        try:
            return super().execute(metadata, spec, configs, out)
        finally:
            with self.condition:
                self.large_pending.subtract({reserve: 1})
                if not self.large_pending[reserve]:
                    del self.large_pending[reserve]
                self.condition.notify_all()


def publish(root, stage, key):
    full = root / "full"
    inventory = v2.read_json(full / "inventory.json")
    if key in inventory:
        return True
    pairs = [pair for pair in collect(stage) if pair["variant"] == key]
    if len(pairs) != 3 or not all(
        pair["rounds"]
        and pair["rounds"][-1]["status"] == "evaluated"
        and (
            metrics.live_pass(pair["rounds"][-1])
            or (
                pair["system"] != "netdojo"
                and pair["rounds"][-1]["round"] == v2.MAX_REPAIRS
            )
        )
        for pair in pairs
    ):
        return False
    data = v2.read_json(stage / "inventory.json")[key]
    if (full / key).exists():
        raise FileExistsError(full / key)
    with TemporaryDirectory(dir=full, prefix=f".{key}-") as pending:
        shutil.copytree(stage / key, Path(pending) / key)
        (Path(pending) / key).replace(full / key)
    run.write_json(full / "inventory.json", inventory | {key: data})
    export(full)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--root", type=Path, default=v2.DEFAULT_ROOT)
    parser.add_argument("--variant", action="append")
    args = parser.parse_args()
    import nika

    source = Path(nika.__file__).resolve().parents[2]
    commit = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    if commit != SOURCE:
        parser.error(f"Use pinned NIKA source {SOURCE}")
    root = args.root
    stage = root / "clos3-supplement"
    stage.mkdir(exist_ok=True)
    progress = root / "v2-clos-STATUS.md"
    cancellations = stage / "cancelled-variants.json"
    cancelled = (
        set(v2.read_json(cancellations)["variants"])
        if cancellations.is_file()
        else set()
    )
    specs, inventory = prepare(root, stage, cancelled)
    if args.action == "prepare":
        return
    selected = list(
        args.variant
        or (*LARGE_RESERVATION, *(k for k in specs if k not in LARGE_RESERVATION))
    )
    if set(selected) - specs.keys():
        parser.error(f"Unknown variants: {sorted(set(selected) - specs.keys())}")
    if args.variant and cancelled.intersection(selected):
        parser.error(f"Cancelled variants: {sorted(cancelled.intersection(selected))}")
    selected = [key for key in selected if key not in cancelled]
    with run.live_slot(), run.batfish_service() as (verifier, namespace):
        run.write_json(stage / "active-batfish.json", {"namespace": namespace})
        with (
            ProcessPoolExecutor(
                max_workers=3, mp_context=multiprocessing.get_context("spawn")
            ) as workers,
            ThreadPoolExecutor(max_workers=1) as static,
            ThreadPoolExecutor(max_workers=6) as baselines,
            ThreadPoolExecutor(max_workers=8) as models,
        ):
            experiment = v2.Experiment(
                stage,
                inventory,
                Scheduler(workers, progress, stage / "capacity-wait.json", 10800),
                static,
                verifier._client._session.port_v2,
                namespace,
            )
            pending = {
                baselines.submit(experiment.baseline, key, specs[key], retry=True): key
                for key in selected
            }
            running = {}
            completed = Counter()
            while pending or running:
                finished, _ = wait(
                    pending.keys() | running.keys(), return_when=FIRST_COMPLETED
                )
                for future in finished:
                    if future in running:
                        record_completion(
                            future,
                            running.pop(future),
                            completed,
                            root,
                            stage,
                            progress,
                        )
                        continue
                    key = pending.pop(future)
                    result = future.result()
                    status(
                        progress,
                        f"{key} NetDojo gate {result['L1']}/{result['L2']}/{result['L3']}/{result['batfish']}.",
                    )
                    if v2.passing_baseline(result, inventory[key]["platform"]):
                        for system in LABELS.keys() - {"netdojo"}:
                            running[
                                models.submit(
                                    experiment.compare, key, specs[key], system
                                )
                            ] = (key, system)
                    elif "waited three hours" in result.get("error", ""):
                        status(
                            progress,
                            f"QUESTION for the author. Which host can provide the recorded memory threshold for {key}?",
                        )
                    export(stage)


def record_completion(future, pair, completed, root, stage, progress):
    future.result()
    key, system = pair
    rounds = sorted((stage / key / system).glob("round-*/result.json"))
    last = v2.read_json(rounds[-1])
    outcome = (
        f"first live pass in Round {last['round']}"
        if metrics.live_pass(last)
        else f"no live pass through Round {last['round']}"
    )
    status(progress, f"{key} {LABELS[system]} {outcome}.")
    completed[key] += 1
    export(stage)
    if completed[key] == 2 and publish(root, stage, key):
        status(progress, f"{key} merged into the principal dataset.")


if __name__ == "__main__":
    main()
