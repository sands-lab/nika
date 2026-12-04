"""Run the full-feedback RQ1 v2 experiment and keep each round resumable."""

import argparse
import json
import multiprocessing
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import docker
from docker.errors import APIError, NotFound

from experiment.audit.admission import available_gib
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.validation.batfish.verifier import BatfishVerifier

from . import metrics, run, validator
from .enterprise import key_bindings, substitute
from .file_provider import CandidateFilesError, generate_files
from .providers import MODELS
from .specs import WP2_PILOT, configuration_paths, environment
from .v2_specs import block_a, block_b, block_c, model_prompt, sonic_supplement
from .v2_summary import export

SONIC_SOURCE = "612dfa49d29e86e74d9e9775fa16799630730179"
MAX_REPAIRS = 8
DEVICE_REJECTION = re.compile(
    r"invalidargument|unknown command|expected end of command|invalid input|syntax error|unsupported schema",
    re.I,
)
DEFAULT_ROOT = Path("runs/llm-config-synthesis")
LIMITS = {
    "small-frr": (4, 20),
    "native-medium": (2, 24),
    "large": (1, 24),
}


def now():
    return datetime.now(UTC).isoformat()


def read_json(path):
    return json.loads(path.read_text())


def build_inventory(root, manifest, *, sonic=False):
    if sonic:
        entries = {"D": dict(sonic_supplement())}
    else:
        a = dict(block_a(manifest))
        entries = {"A": a, "C": dict(block_c()), "B": dict(block_b(a))}
    inventory = {}
    for block, specs in entries.items():
        for key, spec in specs.items():
            env = environment(spec)
            directory = root / key
            directory.mkdir(exist_ok=True)
            (directory / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
            platform = spec.deployment.device_profile or "frr"
            scale = "medium" if "-m-" in key else "large" if "-l-" in key else "small"
            kind = "large" if scale == "large" else "native-medium"
            if scale == "small" and platform == "frr":
                kind = "small-frr"
            if key.startswith("clos-"):
                protocol = "eBGP (Clos)"
            elif key.startswith("campus-"):
                protocol = "OSPF (Campus)"
            elif key.startswith("enterprise-"):
                protocol = "eBGP over WireGuard (Enterprise)"
            else:
                protocol = {
                    "isp-isis": "IS-IS",
                    "isp-ibgp": "iBGP-RR",
                    "isp-rpki": "RPKI",
                    "isp-rtbh": "RTBH",
                }.get("-".join(key.split("-")[:2]), "OSPF+eBGP")
            nodes = (
                len(env.lab.machines)
                if env.lab
                else len(env.plan.nodes) + len(env.traffic.hosts)
            )
            model_input = model_prompt(spec, env)
            if sonic:
                nodes = len(model_input["nodes"])
            consistent_egress = scale == "large" and protocol == "OSPF+eBGP"
            if consistent_egress:
                model_input["instructions"].append(
                    "Within each AS, use a consistent egress preference for each external prefix to avoid forwarding loops, including after a link outage."
                )
            run.write_json(directory / "prompt.json", model_input)
            prompt_hash = sha256((directory / "prompt.json").read_bytes()).hexdigest()
            spec_hash = sha256((directory / "spec.json").read_bytes()).hexdigest()
            routers = len(configuration_paths(env))
            native = getattr(env, "native_routers", {})
            count = len(native) if native else routers
            router_gib = {
                "iosxr": 2.2,
                "routeros": 1.1,
                "nokia_srlinux": 1.6,
                "sonic": 0.4,
            }.get(platform)
            reserve = (
                (nodes - count) * 0.08 + count * router_gib
                if router_gib
                else nodes * 0.08
            )
            inventory[key] = {
                "block": block,
                "platform": platform,
                "scale": scale,
                "protocol": protocol,
                "nodes": nodes,
                "routers": routers,
                "slot": kind,
                "reserve_gib": round(reserve, 2),
                "consistent_egress": consistent_egress,
                "synthesis_backend": validator.synthesis_backend(spec, env),
                "spec_sha256": spec_hash,
                "prompt_sha256": prompt_hash,
                **({"nika_commit": SONIC_SOURCE} if sonic else {}),
            }
    path = root / "inventory.json"
    supplements = (
        {
            key: metadata
            for key, metadata in read_json(path).items()
            if metadata.get("platform") == "sonic"
        }
        if not sonic and path.is_file()
        else {}
    )
    run.write_json(path, inventory | supplements)
    return entries, inventory


class LabScheduler:
    def __init__(self, workers, *, floor=16, prefix=None):
        self.workers = workers
        self.floor = floor
        self.prefix = prefix
        self.condition = threading.Condition()
        self.active = Counter()
        self.admitted = {}
        self.waiting_large = 0

    def eligible(self, kind, reserve=0.0):
        slots, minimum = LIMITS[kind]
        if self.active[kind] >= slots:
            return False
        if self.active["large"] or (kind == "large" and sum(self.active.values())):
            return False
        if (
            kind != "large"
            and self.prioritize_large()
            and not sum(self.active.values())
        ):
            return False
        # MemAvailable already includes routers that completed startup. Keep
        # a growth allowance for their routing and verification processes.
        committed = sum(
            min(2, forecast) if (out / "startup.json").is_file() else forecast
            for out, forecast in self.admitted.items()
        )
        required = max(minimum, self.floor + committed + reserve)
        return available_gib() >= required

    def prioritize_large(self):
        return self.waiting_large > 0

    def execute(self, metadata, spec, configs, out):
        kind, reserve = metadata["slot"], metadata["reserve_gib"]
        joined = time.monotonic()
        with self.condition:
            if kind == "large":
                self.waiting_large += 1
            try:
                while not self.eligible(kind, reserve):
                    if time.monotonic() - joined >= 300:
                        raise RuntimeError(
                            f"Memory admission deferred: {available_gib():.2f} GiB "
                            f"available, {self.floor} GiB floor plus {reserve:.2f} GiB reservation."
                        )
                    self.condition.wait(timeout=5)
                self.active[kind] += 1
                self.admitted[out] = reserve
                minimum = LIMITS[kind][1]
                if self.floor > 16:
                    minimum = max(minimum, self.floor + reserve)
                print(
                    f"{out.parent.parent.name}/{out.parent.name}/{out.name} admitted {kind} {dict(self.active)}",
                    flush=True,
                )
            finally:
                if kind == "large":
                    self.waiting_large -= 1
        try:
            result = self.workers.submit(
                live_worker, spec, configs, out, minimum, self.floor, self.prefix
            ).result()
            return result | {
                "admission_wait_s": max(
                    0.0, time.monotonic() - joined - result["live_wall_s"]
                ),
                "memory_reservation_gib": reserve,
            }
        finally:
            with self.condition:
                self.active[kind] -= 1
                self.admitted.pop(out)
                self.condition.notify_all()


def owned_resources(lab):
    if not lab.is_file():
        return [], []
    data = read_json(lab)
    with closing(docker.from_env()) as client:
        if data["hash"]:
            filters = {"label": f"lab_hash={data['hash']}"}
            return client.containers.list(
                all=True, filters=filters
            ), client.networks.list(filters=filters)
        name = data["name"]
        return (
            [
                container
                for container in client.containers.list(
                    all=True, filters={"name": f"clab-{name}-"}
                )
                if container.name.startswith(f"clab-{name}-")
            ],
            [
                network
                for network in client.networks.list(names=[f"br-{name}"])
                if network.name == f"br-{name}"
            ],
        )


def check_cleanup(out):
    containers, networks = owned_resources(out / "lab.json")
    observed = {
        "containers": [c.name for c in containers],
        "networks": [n.name for n in networks],
    }
    remaining = containers, networks
    for _ in range(5):
        if not any(remaining):
            break
        for resources, options in zip(remaining, ({"force": True}, {}), strict=True):
            for resource in resources:
                try:
                    resource.remove(**options)
                except NotFound:
                    continue
                except APIError as exc:
                    if exc.status_code not in {403, 409}:
                        raise
        time.sleep(2)
        remaining = owned_resources(out / "lab.json")
    observed["remaining_containers"] = [c.name for c in remaining[0]]
    observed["remaining_networks"] = [n.name for n in remaining[1]]
    run.write_json(out / "cleanup.json", observed)
    if any(remaining):
        raise RuntimeError("Lab-owned Docker resources remain after teardown")


def live_worker(spec, configs, out, minimum, floor=16, prefix=None):
    start = time.monotonic()
    result = dict.fromkeys(("L1", "L2", "L3"), "not_run")
    env = environment(spec)
    try:
        spec = resolve_routing_requirements(spec, env)
        observer = validator.runtime_observer(spec, env)
        errors = validator.install(env, configs)
        if errors:
            result.update(L1="failed", startup_errors=errors, startup_ok_routers=0)
        else:
            validator.runtime_checks(
                spec,
                env,
                out,
                result,
                observer,
                minimum=minimum,
                floor=floor,
                prefix=prefix,
            )
    except (validator.HostMemoryPressure, RuntimeError, ValueError, OSError) as exc:
        redact = {key: token for token, key in key_bindings(env).items()}
        result["runtime_error"] = substitute(str(exc), redact)
        if exc.__cause__:
            result["runtime_error_cause"] = substitute(str(exc.__cause__), redact)
    finally:
        check_cleanup(out)
    result["live_wall_s"] = time.monotonic() - start
    return result


def static_worker(spec, configs, out, port, namespace):
    if spec.deployment.device_profile in {"routeros", "nokia_srlinux"}:
        return "unsupported", 0.0
    start = time.monotonic()
    env = environment(spec)
    spec = resolve_routing_requirements(spec, env)
    validator.install(env, configs)
    status = validator.static_checks(
        spec, env, out, BatfishVerifier(port=port), namespace
    )
    return status, time.monotonic() - start


def configured_files(out):
    return {path.stem: path.read_text() for path in (out / "configs").glob("*.conf")}


def base_result(key, system, attempt):
    return {
        "variant": key,
        "system": system,
        "round": attempt,
        "started_at": now(),
        "model": MODELS[system][0] if system in MODELS else None,
        **dict.fromkeys(("L1", "L2", "L3", "batfish"), "not_run"),
    }


def interrupted(result):
    return result.get("status") == "error" and any(
        reason in result.get("error", "")
        for reason in (
            "after shutdown",
            "process in the process pool",
            "process pool is not usable anymore",
            "KeyboardInterrupt",
            "removal of container",
        )
    )


def record(out, result, spec, configs, routers, previous=None, prior_configs=None):
    resolved = resolve_routing_requirements(spec, environment(spec))
    result.update(
        metrics.trajectory(
            out, result, resolved, configs, routers, previous, prior_configs
        )
    )
    result["config_sha256"] = {
        node: sha256(config.encode()).hexdigest()
        for node, config in sorted(configs.items())
    }
    run.write_json(out / "result.json", result)


def passing_baseline(result, platform=None):
    if not metrics.live_pass(result) or result.get("intent_pct", 100) != 100:
        return False
    expected_static = (
        "unsupported" if platform in {None, "routeros", "nokia_srlinux"} else "passed"
    )
    return result["batfish"] == expected_static or (
        platform is None and result["batfish"] == "passed"
    )


class Experiment:
    def __init__(self, root, inventory, scheduler, static, port, namespace):
        self.root = root
        self.inventory = inventory
        self.scheduler = scheduler
        self.static = static
        self.port = port
        self.namespace = namespace
        self.generation = {system: threading.BoundedSemaphore(4) for system in MODELS}
        self.synthesis_slots = threading.BoundedSemaphore(3)

    def validate(self, key, spec, configs, out):
        start = time.monotonic()
        retries = []
        for retry in range(3):
            verification = self.scheduler.execute(
                self.inventory[key], spec, configs, out
            )
            transient = "MemAvailable fell" in verification.get(
                "runtime_error", ""
            ) or (
                not verification.get("startup_errors")
                and verification["L1"] in {"error", "not_run"}
                and any(
                    word in str(verification.get(key, "")).casefold()
                    for key in ("runtime_error", "runtime_error_cause")
                    for word in (
                        "timed out",
                        "timeout",
                        "temporarily unavailable",
                        "connection reset",
                    )
                )
            )
            if self.inventory[key].get("retry_startup_deadline"):
                startup = verification.get("startup_errors", {})
                if startup and all(
                    any(
                        word in message.casefold()
                        for word in (
                            "deadline",
                            "timed out",
                            "timeout",
                            "connection reset",
                            "no container found for node",
                        )
                    )
                    and not DEVICE_REJECTION.search(message)
                    for message in startup.values()
                ):
                    transient = True
                    verification["runtime_error"] = (
                        "Router startup infrastructure failed."
                    )
                transient = transient or verification.get("verification_timeout", False)
            if not transient or retry == 2:
                break
            previous = out / "live-retries" / f"attempt-{retry}"
            previous.mkdir(parents=True)
            for item in out.iterdir():
                if item.name in {
                    "lab.json",
                    "cleanup.json",
                    "containerlab-setup.log",
                    "startup.json",
                } or item.name.startswith(("runtime-", "boot-")):
                    item.rename(previous / item.name)
            run.write_json(previous / "verification.json", verification)
            retries.append(
                {
                    "receipt": str(previous.relative_to(out) / "verification.json"),
                    **verification,
                }
            )
            time.sleep(15 * (retry + 1))
        verification["live_retries"] = retries
        static = self.static.submit(
            static_worker, spec, configs, out, self.port, self.namespace
        )
        verification["batfish"], verification["batfish_wall_s"] = static.result()
        verification["deploy_verify_wall_s"] = time.monotonic() - start
        return verification

    def baseline(self, key, spec, *, retry=False):
        out = self.root / key / "netdojo" / "round-0"
        if (out / "result.json").exists():
            result = read_json(out / "result.json")
            spec_hash = self.inventory[key]["spec_sha256"]
            same_spec = result.get("spec_sha256", spec_hash) == spec_hash
            if (
                same_spec and passing_baseline(result, self.inventory[key]["platform"])
            ) or not retry:
                result.setdefault("llm_wall_s", 0.0)
                result.setdefault("deploy_verify_wall_s", None)
                result.setdefault("total_wall_s", None)
                record(
                    out,
                    result,
                    spec,
                    configured_files(out),
                    self.inventory[key]["routers"],
                )
                return result
        if out.exists():
            previous = out.parent.parent / "baseline-retries" / uuid4().hex[:12]
            previous.parent.mkdir(exist_ok=True)
            out.rename(previous)
        out.mkdir(parents=True)
        result = base_result(key, "netdojo", 0)
        result["spec_sha256"] = self.inventory[key]["spec_sha256"]
        start = time.monotonic()
        configs = {}
        try:
            with self.synthesis_slots:
                synth_started = time.monotonic()
                configs, env = validator.synthesis(
                    spec,
                    environment(spec),
                    out,
                    consistent_egress=self.inventory[key]["consistent_egress"],
                )
                result["synthesis_wall_s"] = time.monotonic() - synth_started
            redact = {value: key for key, value in key_bindings(env).items()}
            configs = {
                node: substitute(config, redact) for node, config in configs.items()
            }
            self.save_configs(out, configs)
            result.update(self.validate(key, spec, configs, out))
            result["status"] = "error" if result.get("runtime_error") else "evaluated"
        except (RuntimeError, ValueError, OSError) as exc:
            result.update(error=str(exc), status="error")
        result.update(
            llm_wall_s=0.0,
            total_wall_s=time.monotonic() - start,
            deploy_verify_wall_s=result.get("deploy_verify_wall_s"),
            finished_at=now(),
        )
        record(out, result, spec, configs, self.inventory[key]["routers"])
        print(
            f"{key}/netdojo {result['L1']} {result['L2']} {result['L3']} {result['batfish']}",
            flush=True,
        )
        return result

    def reuse(self, key, spec, system, directory, prompt, routers):
        old = self.root.parent / "archive/v1-2round-reachability/full" / key
        prior = old / system / "round-0"
        if (
            not (old / "prompt.json").is_file()
            or (old / "prompt.json").read_bytes() != prompt
        ):
            return
        if not (prior / "result.json").is_file():
            return
        result = read_json(prior / "result.json")
        if result.get("status") != "evaluated" or not configured_files(prior):
            return
        out = directory / "round-0"
        shutil.copytree(prior, out)
        result.update(
            model=MODELS[system][0],
            reused_v1_round_0=True,
            original_receipt=str(prior / "result.json"),
            llm_wall_s=result.get("llm_wall_s"),
            deploy_verify_wall_s=result.get("deploy_verify_wall_s"),
            total_wall_s=result.get("total_wall_s"),
        )
        record(out, result, spec, configured_files(out), routers)

    @staticmethod
    def save_configs(out, configs):
        directory = out / "configs"
        directory.mkdir(exist_ok=True)
        for node, config in configs.items():
            (directory / f"{node}.conf").write_text(config)

    def generate(self, system, prompt, expected, configs, feedback, out):
        retries = []
        with self.generation[system]:
            for delay in (30, 90, 180, None):
                start = time.monotonic()
                try:
                    try:
                        candidate, receipt = generate_files(
                            system,
                            prompt,
                            expected,
                            previous=configs,
                            feedback=feedback,
                        )
                        failure = None
                    except CandidateFilesError as exc:
                        candidate, receipt, failure = exc.configs, exc.receipt, str(exc)
                    receipt["retries"] = retries
                    run.write_json(out / "provider-response.json", receipt)
                    return candidate, failure
                except RuntimeError as exc:
                    retries.append(
                        {
                            "error": str(exc),
                            "wall_s": time.monotonic() - start,
                            "at": now(),
                        }
                    )
                    run.write_json(out / "provider-retries.json", retries)
                    transient = any(
                        term in str(exc)
                        for term in (
                            "rate limit",
                            "timeout",
                            "network error",
                            "provider or CLI error",
                        )
                    )
                    if delay is None or not transient:
                        raise
                    time.sleep(delay)

    def round_passes(self, out, result, spec, configs):
        return metrics.live_pass(result)

    def round_feedback(self, out, result, resolved):
        return metrics.redact_feedback(metrics.feedback(out, result, resolved))

    def compare(self, key, spec, system, *, one_round=False):
        baseline = read_json(self.root / key / "netdojo/round-0/result.json")
        spec_hash = self.inventory[key]["spec_sha256"]
        if (
            not passing_baseline(baseline, self.inventory[key]["platform"])
            or baseline.get("spec_sha256", spec_hash) != spec_hash
        ):
            return
        directory = self.root / key / system
        directory.mkdir(exist_ok=True)
        prompt = (directory.parent / "prompt.json").read_bytes()
        expected = {
            node["output_file"]
            for node in json.loads(prompt)["nodes"].values()
            if "output_file" in node
        }
        routers = self.inventory[key]["routers"]
        if not (directory / "round-0").exists():
            self.reuse(key, spec, system, directory, prompt, routers)
        previous, configs, feedback = None, None, None
        for attempt in range(MAX_REPAIRS + 1):
            out = directory / f"round-{attempt}"
            receipt = out / "result.json"
            if receipt.is_file() and interrupted(read_json(receipt)):
                receipt.rename(out / "interrupted-result.json")
            new_round = not receipt.is_file()
            if not new_round:
                result, configs = read_json(receipt), configured_files(out)
            else:
                replay = None
                if out.exists():
                    stash = directory / "interrupted"
                    stash.mkdir(exist_ok=True)
                    replay = out.rename(stash / f"{out.name}-{uuid4().hex[:10]}")
                out.mkdir()
                if feedback is not None:
                    (out / "feedback.json").write_text(feedback)
                result = base_result(key, system, attempt)
                result["spec_sha256"] = spec_hash
                started = time.monotonic()
                prior_configs = configs
                try:
                    saved = configured_files(replay) if replay else {}
                    prior = replay / "candidate.json" if replay else None
                    candidate = read_json(prior) if prior and prior.is_file() else {}
                    file_error = candidate.get("candidate_files_error")
                    if (
                        replay
                        and (
                            (saved and {f"{node}.conf" for node in saved} == expected)
                            or file_error
                        )
                        and (replay / "provider-response.json").is_file()
                    ):
                        configs, bad_files = saved, file_error
                        provider = replay / "provider-response.json"
                        shutil.copy2(provider, out / provider.name)
                        result["llm_wall_s"] = candidate.get("llm_wall_s")
                        result["replayed_candidate"] = str(
                            replay.relative_to(self.root)
                        )
                    else:
                        configs, bad_files = self.generate(
                            system, prompt, expected, configs, feedback, out
                        )
                        result["llm_wall_s"] = time.monotonic() - started
                    self.save_configs(out, configs)
                    run.write_json(
                        out / "candidate.json",
                        {
                            "llm_wall_s": result["llm_wall_s"],
                            **(
                                {"candidate_files_error": bad_files}
                                if bad_files
                                else {}
                            ),
                        },
                    )
                    if bad_files:
                        result.update(
                            L1="failed", startup_errors={"candidate_files": bad_files}
                        )
                        if self.inventory[key]["platform"] in {
                            "routeros",
                            "nokia_srlinux",
                        }:
                            result["batfish"] = "unsupported"
                    else:
                        result.update(self.validate(key, spec, configs, out))
                    result["status"] = (
                        "error" if result.get("runtime_error") else "evaluated"
                    )
                except (RuntimeError, ValueError, OSError) as exc:
                    result.update(error=str(exc), status="error")
                    configs = configured_files(out)
                result.setdefault("llm_wall_s", time.monotonic() - started)
                result.update(
                    deploy_verify_wall_s=result.get("deploy_verify_wall_s"),
                    total_wall_s=(
                        None
                        if result.get("llm_wall_s") is None
                        else time.monotonic()
                        - started
                        + (
                            result["llm_wall_s"]
                            if result.get("replayed_candidate")
                            else 0
                        )
                    ),
                    finished_at=now(),
                )
                record(out, result, spec, configs, routers, previous, prior_configs)
            print(
                f"{key}/{system}/{attempt} {result['L1']} {result['L2']} {result['L3']} {result['batfish']}",
                flush=True,
            )
            if (
                self.round_passes(out, result, spec, configs)
                or result["status"] == "error"
                or (one_round and new_round)
            ):
                break
            feedback = self.round_feedback(
                out, result, resolve_routing_requirements(spec, environment(spec))
            )
            previous = result


def parallel(executor, callable_, jobs):
    futures = [executor.submit(callable_, *args) for args in jobs]
    for future in as_completed(futures):
        yield future.result()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "baseline", "compare", "export"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--manifest", type=Path, default=WP2_PILOT)
    parser.add_argument("--variant", action="append")
    parser.add_argument("--retry-failed-baseline", action="store_true")
    parser.add_argument("--sonic-supplement", action="store_true")
    args = parser.parse_args()
    if args.output is None:
        args.output = DEFAULT_ROOT / (
            "sonic-supplement" if args.sonic_supplement else "full"
        )
    args.output.mkdir(exist_ok=True, parents=True)
    if args.action == "export":
        export(args.output)
        return
    if args.sonic_supplement:
        import nika

        source = Path(nika.__file__).resolve().parents[2]
        commit = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
        if commit != SONIC_SOURCE:
            parser.error(
                f"SONiC requires the NIKA checkout at {SONIC_SOURCE}, loaded {source} at {commit}"
            )
        existing = args.output / "inventory.json"
        if existing.exists() and set(read_json(existing)) != {
            "isp-sonic",
            "isp-isis-sonic",
        }:
            parser.error("Use a separate output directory for the SONiC supplement")
    entries, inventory = build_inventory(
        args.output, args.manifest, sonic=args.sonic_supplement
    )
    if args.action == "prepare":
        return
    requested = set(args.variant or inventory)
    if requested - inventory.keys():
        parser.error(f"Unknown variants: {sorted(requested - inventory.keys())}")
    with run.live_slot(), run.batfish_service() as (verifier, namespace):
        port = verifier._client._session.port_v2
        with (
            ProcessPoolExecutor(
                max_workers=6, mp_context=multiprocessing.get_context("spawn")
            ) as workers,
            ThreadPoolExecutor(max_workers=1) as static,
            ThreadPoolExecutor(max_workers=16) as lanes,
        ):
            experiment = Experiment(
                args.output, inventory, LabScheduler(workers), static, port, namespace
            )
            if args.action == "baseline":
                selected = (
                    (key, spec)
                    for group in entries.values()
                    for key, spec in group.items()
                    if key in requested
                )

                def baseline(key, spec):
                    return experiment.baseline(
                        key, spec, retry=args.retry_failed_baseline
                    )

                for _ in parallel(lanes, baseline, selected):
                    export(args.output)
                return
            absent = [
                key
                for key in inventory
                if not (args.output / key / "netdojo/round-0/result.json").is_file()
            ]
            if absent:
                raise RuntimeError(f"Stage 1 baseline receipts are missing: {absent}")
            if args.sonic_supplement:
                failed = [
                    key
                    for key in inventory
                    if not passing_baseline(
                        read_json(args.output / key / "netdojo/round-0/result.json"),
                        "sonic",
                    )
                ]
                if failed:
                    raise RuntimeError(
                        f"SONiC baseline must pass both variants before model comparison: {failed}"
                    )
            for block, group in entries.items():
                for scale in dict.fromkeys(inventory[key]["scale"] for key in group):
                    selected = [
                        key
                        for key in group
                        if key in requested and inventory[key]["scale"] == scale
                    ]
                    jobs = (
                        (key, group[key], system)
                        for key in selected
                        for system in MODELS
                    )
                    for _ in parallel(lanes, experiment.compare, jobs):
                        export(args.output)
                export(args.output, completed_block=block if not args.variant else None)


if __name__ == "__main__":
    main()
