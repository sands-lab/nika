"""Run and independently audit model trials with the frozen RQ1 validator."""

import multiprocessing
import sys
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import closing, nullcontext
from hashlib import sha256
from pathlib import Path

import docker
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from . import isis_supplement, metrics, run, v2, validator
from .providers import MODELS
from .specs import configuration_paths, environment


def pin_images(images, aliases):
    load_local_id = validator.local_image_id

    def local_id(ref):
        identity = images.get(ref)
        if identity is None:
            raise RuntimeError(f"Unrecorded runtime image {ref}")
        if load_local_id(identity) != identity:
            raise RuntimeError(f"Runtime image {ref} no longer resolves to {identity}")
        return identity

    validator.local_image_id = local_id
    if not aliases:
        return

    import yaml
    from nika.net_env.base import NetworkEnvBase

    create_files = NetworkEnvBase._ensure_runtime_files

    def prepare_and_pin(env):
        create_files(env)
        if env.backend != "containerlab" or env.topology_file is None:
            return
        topology = yaml.safe_load(env.topology_file.read_text())
        deployment = topology["topology"]
        changed = False
        for groups in (deployment.get("nodes", {}), deployment.get("kinds", {})):
            for node in groups.values():
                reference = node.get("image")
                if reference not in aliases:
                    continue
                alias = aliases[reference]
                if load_local_id(alias) != images[reference]:
                    raise RuntimeError(f"Pinned Containerlab image changed: {alias}")
                node["image"] = alias
                changed = True
        if changed:
            env.topology_file.write_text(yaml.safe_dump(topology, sort_keys=False))

    NetworkEnvBase._ensure_runtime_files = prepare_and_pin


class TrialMixin:
    def reuse(self, *_args):
        """Start each new trial without loading a candidate from any other run."""


class Trial(TrialMixin, v2.Experiment):
    pass


class AbileneTrial(TrialMixin, isis_supplement.IsisExperiment):
    pass


def audit_run(root, key, model, experiment, spec, images):
    output = root / key / model
    resolved = resolve_routing_requirements(spec, environment(spec))
    meta = experiment.inventory[key]
    previous, prior_configs = None, None
    first_pass = None
    rounds = []
    for path in sorted(output.glob("round-*/result.json")):
        out = path.parent
        result = v2.read_json(path)
        assert (result["variant"], result["system"], result["round"]) == (
            key,
            model,
            len(rounds),
        )
        assert first_pass is None, "An evaluated round followed a live pass"
        assert result["spec_sha256"] == meta["spec_sha256"]
        configs = v2.configured_files(out)
        assert result["config_sha256"] == {
            node: sha256(config.encode()).hexdigest()
            for node, config in configs.items()
        }
        actual_feedback = out / "feedback.json"
        if previous is None:
            assert not actual_feedback.exists()
        else:
            prior_path = out.with_name(f"round-{result['round'] - 1}")
            expected = experiment.round_feedback(prior_path, previous, resolved)
            assert actual_feedback.read_text() == expected
        measured = metrics.trajectory(
            out, result, resolved, configs, meta["routers"], previous, prior_configs
        )
        assert all(result[k] == value for k, value in measured.items())
        if (out / "lab.json").exists():
            lab = v2.read_json(out / "lab.json")
            assert lab["images"] == images
        if result["status"] != "error":
            provider = v2.read_json(out / "provider-response.json")
            assert provider["model"] == MODELS[model][0]
            assert (
                provider["mode"] == "subscription"
                and provider["workspace"] == "bubblewrap"
            )
            if result["L1"] == "passed":
                for label, contract in metrics.scopes(resolved):
                    receipt = v2.read_json(out / f"runtime-{label}.json")
                    assert {row["intent"] for row in receipt["results"]} == {
                        intent.id for intent in contract.intents
                    }
                assert (result["L2"] == "passed") == (
                    measured["reachability_pct"] == 100
                )
                assert (result["L3"] == "passed") == (measured["intent_pct"] == 100)
            if experiment.round_passes(out, result, spec, configs):
                first_pass = result["round"]
        rounds.append(
            {
                "round": result["round"],
                "status": result["status"],
                "config_sha256": result["config_sha256"],
            }
        )
        previous, prior_configs = result, configs
    if not rounds:
        raise RuntimeError(f"{output} produced no receipts")
    status = (
        "passed"
        if first_pass is not None
        else "infrastructure-error"
        if previous["status"] == "error"
        else "budget-exhausted"
        if rounds[-1]["round"] == v2.MAX_REPAIRS
        else "incomplete"
    )
    run.write_json(
        output / "replicate-audit.json",
        {
            "first_pass_round": first_pass,
            "state": status,
            "rounds": rounds,
            "prompt_sha256": meta["prompt_sha256"],
            "baseline_sha256": meta["baseline_sha256"],
            "images": images,
        },
    )
    print(
        f"{root.name} {key} {model} {status} in Round {rounds[-1]['round']}", flush=True
    )
    return status


def check_cleanup(root, work, prefix, paths, namespace, port):
    owned = []
    identities = []
    for path in paths:
        for receipt in path.rglob("lab.json"):
            lab = v2.read_json(receipt)
            if not lab["name"].startswith(prefix):
                continue
            v2.check_cleanup(receipt.parent)
            owned.append(str(receipt.relative_to(root)))
            identities.append({"name": lab["name"], "hash": lab["hash"]})

    batfish_networks = []
    with closing(docker.from_env()) as client:
        name_filters = [f"clab-{prefix}"]
        if namespace:
            name_filters.append(f"{namespace}-batfish")
        containers = client.api.containers(all=True, filters={"name": name_filters})
        names = {name.lstrip("/") for row in containers for name in row["Names"]}
        leftovers = sorted(
            name
            for name in names
            if name.startswith(f"clab-{prefix}")
            or (namespace and name == f"{namespace}-batfish")
        )
        networks = client.api.networks(filters={"name": f"br-{prefix}"})
        docker_networks = [
            row["Name"] for row in networks if row["Name"].startswith(f"br-{prefix}")
        ]
        if namespace and port == 9996:
            from pybatfish.client.session import Session

            session = Session(host="127.0.0.1", port_v2=port, load_questions=False)
            batfish_networks = [
                n for n in session.list_networks() if n.startswith(f"nika_{namespace}-")
            ]
    audit = {
        "clean": not (leftovers or docker_networks or batfish_networks),
        "lab_receipts": owned,
        "lab_identities": identities,
        "remaining_containers": leftovers,
        "remaining_docker_networks": docker_networks,
        "batfish_namespace": namespace,
        "remaining_batfish_networks": batfish_networks,
    }
    run.write_json(work / "cleanup.json", audit)
    assert audit["clean"], audit


def run_batch(root, work, metadata):
    meta = metadata["metadata"]
    key = meta["variant"]
    images, prefix = metadata["image_ids"], metadata["prefix"]
    aliases = metadata.get("image_aliases", {})
    jobs = metadata["jobs"]
    spec = ScenarioExperiment.model_validate_json(
        (root / f"trial-{jobs[0][0]}" / key / "spec.json").read_text()
    )
    assert v2.MAX_REPAIRS == 8
    env = environment(spec)
    expected = set(configuration_paths(env))
    for trial, _ in jobs:
        out = root / f"trial-{trial}" / key
        files = ["prompt.json", "spec.json", "netdojo/round-0/result.json"]
        for filename, digest in zip(
            files, ("prompt_sha256", "spec_sha256", "baseline_sha256"), strict=True
        ):
            assert sha256((out / filename).read_bytes()).hexdigest() == meta[digest]
        assert v2.passing_baseline(v2.read_json(out / files[-1]), meta["platform"])
        prompt = v2.read_json(out / files[0])
        assert {
            name for name, node in prompt["nodes"].items() if "output_file" in node
        } == expected
    static_supported = meta["platform"] in {"frr", "iosxr", "sonic"}
    lab_count = 1 if meta["slot"] == "large" else 2
    service = run.batfish_service() if static_supported else nullcontext((None, None))
    port, namespace = None, None
    paths = [root / f"trial-{trial}" / key / model for trial, model in jobs]
    try:
        with (
            service as (batfish, namespace),
            ProcessPoolExecutor(
                max_workers=lab_count,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=pin_images,
                initargs=(images, aliases),
            ) as workers,
            ThreadPoolExecutor(max_workers=1) as static,
            ThreadPoolExecutor(max_workers=len(jobs)) as generators,
        ):
            if batfish:
                port = batfish._client._session.port_v2
            run.write_json(
                work / "batfish.json", {"namespace": namespace, "port": port}
            )
            v2.LIMITS["small-frr"] = (2, 20)
            scheduler = v2.LabScheduler(
                workers, floor=metadata["floor_gib"], prefix=prefix
            )
            semaphores = {model: threading.BoundedSemaphore(2) for model in MODELS}
            cls = AbileneTrial if key == "isp-isis-routeros" else Trial
            runners = {
                trial: cls(
                    root / f"trial-{trial}",
                    {key: meta},
                    scheduler,
                    static,
                    port,
                    namespace,
                )
                for trial in {job[0] for job in jobs}
            }

            def compare_one(trial, model):
                experiment = runners[trial]
                out = paths[jobs.index([trial, model])]
                prior = sorted(out.glob("round-*/result.json"))
                if prior and v2.read_json(prior[-1])["status"] == "error":
                    # Preserve the failed infrastructure attempt before replaying the same round.
                    prior[-1].rename(prior[-1].with_name("interrupted-result.json"))
                experiment.generation = semaphores
                experiment.compare(key, spec, model)
                return audit_run(experiment.root, key, model, experiment, spec, images)

            futures = [
                generators.submit(compare_one, trial, model) for trial, model in jobs
            ]
            states = [future.result() for future in as_completed(futures)]
        return all(state in {"passed", "budget-exhausted"} for state in states)
    finally:
        check_cleanup(root, work, prefix, paths, namespace, port)


def main():
    root, work = map(Path, sys.argv[1:])
    metadata = v2.read_json(work / "batch.json")
    batch_paths = [
        root / f"trial-{trial}" / metadata["metadata"]["variant"] / model
        for trial, model in metadata["jobs"]
    ]
    try:
        return 0 if run_batch(root, work, metadata) else 1
    finally:
        if (
            not (work / "cleanup.json").exists()
            and not (work / "batfish.json").exists()
        ):
            check_cleanup(root, work, metadata["prefix"], batch_paths, None, None)


if __name__ == "__main__":
    sys.exit(main())
