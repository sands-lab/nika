"""Prepare or run the RQ1 configuration comparison."""

import argparse
import fcntl
import json
import re
import os
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

import docker
from docker.errors import NotFound

from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.validation.batfish.service import (
    BATFISH_CONTAINER_NAME,
    BATFISH_IMAGE,
    _batfish_heap,
    _wait_for_service,
)
from nika.validation.batfish.verifier import BatfishVerifier

from .enterprise import key_bindings, substitute
from .providers import MODELS, generate, preflight
from .specs import WP2_PILOT, environment, prompt, variants
from .summary import write_summary
from .validator import (
    evaluate,
    ping_contract,
    synthesis,
    synthesis_backend,
    wait_for_boot_memory,
)


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def prepare(entries, root):
    inventory = {}
    for key, spec in entries:
        directory = root / key
        directory.mkdir()
        (directory / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
        try:
            env = environment(spec)
            model_input = prompt(spec, env)
            resolved = resolve_routing_requirements(spec, env)
            ping_contract(resolved)
        except (KeyError, ValueError) as exc:
            inventory[key] = {"status": "blocked", "reason": str(exc)}
            continue
        write_json(directory / "prompt.json", model_input)
        inventory[key] = {"status": "prepared", "netdojo": "supported"}
        try:
            inventory[key]["synthesis_backend"] = synthesis_backend(spec, env)
        except ValueError as exc:
            inventory[key].update(netdojo="unsupported", reason=str(exc))
    write_json(root / "inventory.json", inventory)
    return inventory


@contextmanager
def live_slot():
    lock_path = Path(gettempdir()) / f"nika-config-synthesis-{os.getuid()}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def batfish_service():
    namespace = f"rq1-{uuid4().hex}"
    with closing(docker.from_env()) as client:
        try:
            original = client.containers.get(BATFISH_CONTAINER_NAME)
        except NotFound:
            original = None
        if original is None or original.status != "running":
            wait_for_boot_memory()
            container = client.containers.create(
                BATFISH_IMAGE,
                name=f"{namespace}-batfish",
                ports={"9996/tcp": ("127.0.0.1", None)},
                environment={"JAVA_TOOL_OPTIONS": f"-Xmx{_batfish_heap()}"},
            )
            try:
                container.start()
                container.reload()
                port = int(container.ports["9996/tcp"][0]["HostPort"])
                _wait_for_service("127.0.0.1", port, 120)
                yield BatfishVerifier(port=port), namespace
            finally:
                container.remove(force=True)
            return
        from pybatfish.client.session import Session

        try:
            _wait_for_service("127.0.0.1", 9996, 120)
            yield BatfishVerifier(), namespace
        finally:
            client_session = Session(
                host="127.0.0.1", port_v2=9996, load_questions=False
            )
            for network in client_session.list_networks():
                if network.startswith(f"nika_{namespace}-"):
                    client_session.delete_network(network)


def decode_candidate(answer, expected):
    fenced = re.fullmatch(
        r"```(?:json)?[ \t]*\r?\n(.*)\r?\n```", answer.strip(), re.S | re.I
    )
    if fenced:
        answer = fenced[1]
    files = json.loads(answer)
    if (
        not isinstance(files, dict)
        or set(files) != expected
        or not all(isinstance(value, str) and value.strip() for value in files.values())
    ):
        raise ValueError(
            "Response must contain complete text for each expected filename"
        )
    return {name.removesuffix(".conf"): value for name, value in files.items()}


def run_system(
    key,
    spec,
    system,
    root,
    availability,
    verifier,
    namespace,
    provider_mode,
):
    directory = root / key / system
    directory.mkdir()
    history = []
    user_input = ""
    expected = set()
    if availability["status"] == "prepared":
        user_input = (root / key / "prompt.json").read_text()
        expected = {
            data["output_file"]
            for data in json.loads(user_input)["nodes"].values()
            if "output_file" in data
        }
    for attempt in range(1 if system == "netdojo" else 3):
        output = directory / f"round-{attempt}"
        output.mkdir()
        result = {
            "variant": key,
            "system": system,
            "round": attempt,
            **dict.fromkeys(("L1", "L2", "L3", "batfish"), "not_run"),
        }
        if availability["status"] == "blocked" or (
            system == "netdojo" and availability["netdojo"] == "unsupported"
        ):
            result.update(status="unsupported", error=availability["reason"])
        else:
            try:
                env = environment(spec)
                if system == "netdojo":
                    configs, env = synthesis(spec, env, output)
                else:
                    (output / "request.txt").write_text(user_input)
                    answer, receipt = generate(
                        system, user_input, history, mode=provider_mode
                    )
                    write_json(output / "provider-response.json", receipt)
                    (output / "response.txt").write_text(answer)
                    configs = decode_candidate(answer, expected)
                    history += [
                        {"role": "user", "content": user_input},
                        {"role": "assistant", "content": answer},
                    ]
                config_dir = output / "configs"
                config_dir.mkdir()
                redact = {key: token for token, key in key_bindings(env).items()}
                for node, config in configs.items():
                    (config_dir / f"{node}.conf").write_text(substitute(config, redact))
                result.update(evaluate(spec, env, configs, output, verifier, namespace))
                result["status"] = (
                    "error" if result.get("runtime_error") else "evaluated"
                )
            except (ValueError, RuntimeError) as exc:
                result.update(status="error", error=str(exc))
        write_json(output / "result.json", result)
        if (
            system == "netdojo"
            or result["status"] != "evaluated"
            or (result["L1"] != "failed" and result["L2"] != "failed")
        ):
            break
        user_input = (
            "Return a complete replacement JSON object using the original filenames.\n"
            + json.dumps(
                {
                    "router_startup_errors": result.get("startup_errors", {}),
                    "failed_ping_pairs": result.get("failed_ping_pairs", []),
                },
                indent=2,
            )
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["dry-run", "preflight", "live", "summary"])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--wp2-manifest", default=WP2_PILOT, type=Path)
    parser.add_argument("--variant", action="append")
    parser.add_argument(
        "--provider-mode", choices=("subscription", "api"), default="subscription"
    )
    args = parser.parse_args()
    if args.mode == "preflight":
        preflight(args.provider_mode)
        return
    if args.output is None:
        parser.error("--output is required")
    root = args.output.resolve()
    if args.mode == "summary":
        write_summary(root)
        return
    entries = list(variants(args.wp2_manifest))
    if args.variant:
        unknown = set(args.variant) - {key for key, _ in entries}
        if unknown:
            parser.error(f"Unknown variants {sorted(unknown)}")
        entries = [(key, spec) for key, spec in entries if key in args.variant]
    if args.mode == "live":
        with live_slot():
            run_live(args, root, entries)
    else:
        root.mkdir(parents=True)
        print(json.dumps(prepare(entries, root), indent=2))


def run_live(args, root, entries):
    if root.exists():
        raise FileExistsError(root)
    preflight(args.provider_mode)
    root.mkdir(parents=True)
    inventory = prepare(entries, root)
    with batfish_service() as (verifier, namespace):
        for key, spec in entries:
            print(f"Evaluating {key}", flush=True)
            device = spec.deployment.device_profile
            for system in ("netdojo", *MODELS):
                run_system(
                    key,
                    spec,
                    system,
                    root,
                    inventory[key],
                    verifier if device != "routeros" else None,
                    namespace,
                    args.provider_mode,
                )
                write_summary(root)


if __name__ == "__main__":
    main()
