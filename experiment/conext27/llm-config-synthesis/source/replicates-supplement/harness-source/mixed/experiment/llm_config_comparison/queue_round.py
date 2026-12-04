"""Execute one round using the archived verifier and shared admission budgets."""

import sys
import time
from concurrent.futures import Future
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import docker
from queue_coordination import lab_budget, mem, provider_slot, reservation

from . import run, v2, validator
from .replicate_batch import AbileneTrial, Trial, audit_run, check_cleanup, pin_images
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from .specs import configuration_paths, environment

BATFISH_ID = "sha256:d9e0bc38c810b5df9811275f4c040d13415f8abe325c462c48fa1c42d567dbaf"


def guarded_boot(minimum=22):
    available = mem()
    if available < minimum:
        raise RuntimeError(
            f"Memory admission deferred before boot at {available:.2f} GiB"
        )
    return available


class RoundGeneration:
    def generate(self, system, *args):
        with provider_slot(system):
            return super().generate(system, *args)


class StandardRound(RoundGeneration, Trial):
    pass


class AbileneRound(RoundGeneration, AbileneTrial):
    pass


class LiveCheck:
    def __init__(self, work, floor, prefix):
        self.work, self.floor, self.prefix = work, floor, prefix

    def execute(self, meta, spec, configs, out):
        start = time.monotonic()
        budget = lab_budget(meta)
        with reservation(self.work, budget, out / "startup.json"):
            minimum = max(budget["minimum_gib"], self.floor + budget["reserve_gib"])
            result = v2.live_worker(
                spec, configs, out, minimum, self.floor, self.prefix
            )
        return result | {
            "admission_wait_s": max(
                0, time.monotonic() - start - result["live_wall_s"]
            ),
            "memory_reservation_gib": budget["reserve_gib"],
        }


class StaticCheck:
    def __init__(self, work, floor):
        self.work, self.floor = work, floor
        self.namespace, self.port = None, None
        self.heap_gib = 2

    def submit(self, worker, spec, configs, out, _port, _namespace):
        future = Future()
        future.set_result(self.verify(worker, spec, configs, out))
        return future

    def verify(self, worker, spec, configs, out):
        if spec.deployment.device_profile in {"routeros", "nokia_srlinux"}:
            return "unsupported", 0.0
        reserve_gib = self.heap_gib + 1
        budget = {
            "kind": "static",
            "heavy": False,
            "reserve_gib": reserve_gib,
            "minimum_gib": self.floor + reserve_gib,
        }
        self.namespace = f"rq1-{uuid4().hex}"
        with (
            reservation(self.work, budget) as available,
            closing(docker.from_env()) as client,
        ):
            observed = {"min_memavailable_gib": available}
            run.write_json(
                self.work / "batfish.json", {"namespace": self.namespace, "port": None}
            )
            container = client.containers.create(
                BATFISH_ID,
                name=f"{self.namespace}-batfish",
                ports={"9996/tcp": ("127.0.0.1", None)},
                environment={"JAVA_TOOL_OPTIONS": f"-Xmx{self.heap_gib}g"},
                mem_limit=f"{reserve_gib}g",
            )
            try:
                with validator.watch_lab_memory(observed, self.floor):
                    container.start()
                    container.reload()
                    self.port = int(container.ports["9996/tcp"][0]["HostPort"])
                    run.write_json(
                        self.work / "batfish.json",
                        {"namespace": self.namespace, "port": self.port},
                    )
                    run._wait_for_service("127.0.0.1", self.port, 120)
                    result = worker(spec, configs, out, self.port, self.namespace)
                    if result[0] == "error":
                        container.reload()
                        if container.attrs["State"].get("OOMKilled"):
                            raise RuntimeError(
                                "Batfish sidecar exceeded its memory limit"
                            )
                    return result
            except validator.HostMemoryPressure as exc:
                raise RuntimeError(str(exc)) from exc
            finally:
                container.remove(force=True)
                run.write_json(self.work / "static-memory.json", observed)


def main():
    root, work = map(Path, sys.argv[1:])
    data = v2.read_json(work / "batch.json")
    meta, prefix = data["metadata"], data["prefix"]
    key, (trial, model) = meta["variant"], data["jobs"][0]
    scope = root / f"trial-{trial}"
    directory = scope / key
    path = directory / model
    backend = AbileneRound if key == "isp-isis-routeros" else StandardRound
    images = data["image_ids"]
    static = StaticCheck(work, data["floor_gib"])
    try:
        for filename, field in (
            ("spec.json", "spec_sha256"),
            ("prompt.json", "prompt_sha256"),
            ("netdojo/round-0/result.json", "baseline_sha256"),
        ):
            assert (
                sha256((directory / filename).read_bytes()).hexdigest() == meta[field]
            )
        baseline = v2.read_json(directory / "netdojo/round-0/result.json")
        assert v2.passing_baseline(baseline, meta["platform"])
        spec = ScenarioExperiment.model_validate_json(
            (directory / "spec.json").read_text()
        )
        prompt = v2.read_json(directory / "prompt.json")
        assert {
            name for name, node in prompt["nodes"].items() if "output_file" in node
        } == set(configuration_paths(environment(spec)))
        pin_images(images, data["image_aliases"])
        validator.wait_for_boot_memory = guarded_boot
        old = sorted(path.glob("round-*/result.json"))
        if old:
            previous = v2.read_json(old[-1])
            if previous["status"] == "error":
                prior = old[-1].parent.rglob("interrupted-result-*.json")
                if any(
                    "Batfish sidecar exceeded" in row.get("error", "")
                    for row in [previous, *(v2.read_json(path) for path in prior)]
                ):
                    static.heap_gib = 8
                old[-1].rename(
                    old[-1].with_name(f"interrupted-result-{uuid4().hex[:8]}.json")
                )
        runner = backend(
            scope,
            {key: meta},
            LiveCheck(work, data["floor_gib"], prefix),
            static,
            None,
            None,
        )
        runner.compare(key, spec, model, one_round=True)
        state = audit_run(scope, key, model, runner, spec, images)
        run.write_json(work / "outcome.json", {"state": state})
    finally:
        check_cleanup(root, work, prefix, [path], static.namespace, static.port)


if __name__ == "__main__":
    main()
