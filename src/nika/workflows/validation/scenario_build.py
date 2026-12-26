"""Reuse verified scenario deployment choices and configurations at session startup."""

import hashlib
import json
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from nika.net_env.experiment_spec import (
    ENV_ROUTING_MODELS,
    ScenarioExperiment,
)
from nika.net_env.net_env_pool import load_net_env_class, scenario_fixes_protocols
from nika.net_env.synthesis.configuration import NETLAB_SCRIPT_DIR, RouterConfigs
from nika.net_env.synthesis.parameters import RoutingParameters

_REBUILD = "Rebuild with validate_scenario_design using the original spec."


def _candidate_files(configs: RouterConfigs, *, yaml: bool) -> dict[str, str]:
    suffix = "yaml" if yaml else "conf"
    return {
        **{f"{name}.{suffix}": text for name, text in configs.items()},
        **{
            f"{name}.{module}.sh": script
            for name, modules in configs.scripts.items()
            for module, script in modules.items()
        },
    }


def configuration_manifest(
    directory: Path, spec: ScenarioExperiment, configs: RouterConfigs | None = None
) -> dict:
    """Bind the accepted configuration and deployment inputs to the summary."""
    sources = ["original-spec.json"]
    if spec.completion is not None:
        sources.append("routing-parameters.json")
    if spec.routing_model == "netkat":
        sources.append("candidate.json")
    hashes = {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in sources
    }
    if configs is None:
        return {"sha256": hashes}
    files = _candidate_files(configs, yaml=spec.routing_model in {"srl-bgp", "srl-isp"})
    hashes.update(
        {
            f"candidate-configs/{name}": hashlib.sha256(text.encode()).hexdigest()
            for name, text in files.items()
        }
    )
    return {
        "routers": sorted(configs),
        "scripts": {n: sorted(modules) for n, modules in configs.scripts.items()},
        "sha256": hashes,
    }


def scenario_start_kwargs(
    spec: ScenarioExperiment,
    parameters: RoutingParameters | None,
    *,
    configs: dict[str, str] | None = None,
) -> dict:
    """Bind the same deployment choices during verification and later execution."""
    options = spec.deployment.model_dump(exclude_none=True)
    if spec.routing_model in ENV_ROUTING_MODELS:
        options["routing_model"] = spec.routing_model
    if scenario_fixes_protocols(spec.scenario):
        # These constructors retain their registered protocol stack.
        for key in ("igp", "bgp_mode", "rpki", "device_profile"):
            options.pop(key, None)
    return {
        **({"routing_configs": configs} if configs is not None else {}),
        "scenario": spec.scenario,
        "topo_size": spec.topo_size,
        **options,
        "routing_parameters": parameters.model_dump(mode="json")
        if parameters
        else None,
        "static_validation": False,
    }


@contextmanager
def validation_session(
    spec: ScenarioExperiment,
    output: Path,
    parameters: RoutingParameters | None = None,
    *,
    configs: RouterConfigs | None = None,
):
    """Deploy the exact candidate and release only this validation run's session."""
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.execution.env_start import start_net_env
    from nika.execution.session_close import close_session
    from nika.metrics.stack import ensure_monitoring_hooks_registered
    from nika.runtime.factory import runtime_for_session
    from nika.utils.session import Session

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()

    kind = "forwarding" if spec.routing_model == "netkat" else "routing"
    session_id = f"{kind}-spec-{uuid4().hex[:12]}"
    # Startup owns rollback. A failed registration may belong to another run.
    start_net_env(
        **scenario_start_kwargs(spec, parameters, configs=configs),
        session_id=session_id,
        session_dir=str(output / "runtime"),
    )
    try:
        session = Session().load_running_session(session_id)
        yield session_id, session, runtime_for_session(session)
    finally:
        with suppress(FileNotFoundError):
            close_session(session_id=session_id)


def save_candidate_configs(
    directory: Path, env, configs: dict[str, str], *, yaml: bool = False
) -> RouterConfigs:
    """Capture the router text and Linux scripts installed for validation."""
    scripts = {}
    required = env.required_routing_scripts(
        getattr(env, "topo_size", None), getattr(env, "device_profile", None)
    )
    if required and (
        not required.keys() <= configs.keys()
        or configs.keys() != env.routing_design.routers.keys()
    ):
        raise ValueError("Missing candidate router configurations")
    for name, modules in required.items():
        scripts[name] = {}
        for module in modules:
            path = f"{NETLAB_SCRIPT_DIR}/{module}.sh"
            script = env.lab.machines[name].fs.readtext(path.lstrip("/"))
            scripts[name][module] = script
    candidates = RouterConfigs(configs, scripts=scripts)
    files = _candidate_files(candidates, yaml=yaml)
    for filename, text in files.items():
        if Path(filename).name != filename or not text.strip():
            raise ValueError(f"Invalid candidate file: {filename}")
        if (directory / filename).is_symlink():
            raise ValueError(f"Candidate file is a symbolic link: {filename}")
    directory.mkdir(exist_ok=True)
    for previous in directory.iterdir():
        if previous.suffix in {".conf", ".yaml"} and previous.name not in files:
            previous.unlink()
    for filename, text in files.items():
        (directory / filename).write_text(text)
    return candidates


def load_scenario_build(directory: Path) -> dict:
    """Read a successful construction's startup arguments without running tools.

    The saved summary retains whether acceptance was static-only or also covered
    native execution. This loader does not add verification evidence.
    """
    summary = json.loads((directory / "summary.json").read_text())
    if summary.get("status") != "passed":
        raise ValueError("Scenario build requires a successful validation summary")
    configuration = summary.get("configuration", {})
    if (
        not isinstance(configuration, dict)
        or not isinstance(configuration.get("sha256"), dict)
        or not configuration["sha256"]
    ):
        raise ValueError(f"Missing saved build checksums. {_REBUILD}")
    hashes = configuration["sha256"].copy()

    def read(name: str) -> str:
        path = directory / name
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"Missing saved build file {name}. {_REBUILD}")
        data = path.read_bytes()
        if not data.strip() or hashlib.sha256(data).hexdigest() != hashes.pop(
            name, None
        ):
            raise ValueError(f"Changed saved build file {name}. {_REBUILD}")
        return data.decode()

    spec = ScenarioExperiment.model_validate_json(read("original-spec.json"))
    if spec.routing_model == "sonic":
        raise ValueError(
            "SONiC validation saves static analysis inputs only, without a complete runtime configuration"
        )
    parameters = (
        RoutingParameters.model_validate_json(read("routing-parameters.json"))
        if spec.completion is not None
        else None
    )
    configs = None
    if spec.routing_model == "netkat":
        read("candidate.json")
    else:
        cls = load_net_env_class(spec.scenario, backend=spec.deployment.backend)
        required = cls.required_routing_scripts(
            spec.topo_size, spec.deployment.device_profile
        )
        if configuration.get("scripts") != {n: sorted(m) for n, m in required.items()}:
            raise ValueError(
                f"Routing script manifest does not match the deployment. {_REBUILD}"
            )
        candidates = directory / "candidate-configs"
        suffix = ".yaml" if spec.routing_model in {"srl-bgp", "srl-isp"} else ".conf"
        paths = [p for p in candidates.glob("*") if p.suffix in {".conf", ".yaml"}]
        if not paths or sorted(p.stem for p in paths) != configuration.get("routers"):
            raise FileNotFoundError(
                f"Saved construction has extra or missing candidate configurations. {_REBUILD}"
            )
        if any(p.suffix != suffix for p in paths):
            raise ValueError(f"Unexpected candidate configuration format. {_REBUILD}")
        configs = RouterConfigs(
            {p.stem: read(f"candidate-configs/{p.name}") for p in paths},
            scripts={
                name: {
                    module: read(f"candidate-configs/{name}.{module}.sh")
                    for module in modules
                }
                for name, modules in required.items()
            },
        )
    if hashes:
        raise ValueError(f"Unexpected saved build files {sorted(hashes)}. {_REBUILD}")
    return scenario_start_kwargs(spec, parameters, configs=configs)
