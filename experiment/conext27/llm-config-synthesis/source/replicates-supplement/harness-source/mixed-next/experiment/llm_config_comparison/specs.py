"""Load the 12 comparisons and render their model inputs."""

import json
from pathlib import Path

import yaml

from nika.net_env.native_routers import native_platform
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.utils.iosxr.common import iosxr_interface
from nika.net_env.utils.routeros.common import CONFIG_FILE_PATH as ROUTEROS_CONFIG_PATH
from nika.net_env.utils.routeros.common import routeros_port
from nika.validation.batfish.kathara import startup_addresses, startup_static_routes
from nika.validation.batfish.vendor_bgp import vendor_addresses
from nika.workflows.validation.benchmark_routing import build_benchmark_isp_experiment
from nika.workflows.validation.scenario_build import scenario_start_kwargs
from nika.workflows.validation.scenario_spec import ScenarioExperiment

from .clos import clos_experiment
from .enterprise import fixed_overlay
from .sonic import topology as sonic_topology
from .srl import link_inventory, topology

SPEC_DIR = Path(__file__).resolve().parents[1] / "scenario_validation"
WP2_PILOT = Path("runs/wp2/configs/pilot-candidate.yaml")
PLATFORMS = ("frr", "iosxr", "routeros")


def variants(manifest):
    cases = yaml.safe_load(manifest.read_text())["cases"]
    (pilot,) = [c for c in cases if c["scenario"] == "isp_dfn-bwin"]
    if pilot["topo_size"] != "s":
        raise ValueError("The WP2 reference must use the small topology")
    for platform in PLATFORMS:
        suffix = "" if platform == "frr" else f"-{platform}"
        yield f"clos-{platform}", clos_experiment(platform)
        for name in ("campus", "enterprise"):
            path = SPEC_DIR / f"{name}{suffix}.json"
            payload = json.loads(path.read_text())
            for mutation in payload.get("counterexamples", []) + payload.get(
                "failure_checks", []
            ):
                # This checkout binds controls using their concrete old/new edits.
                mutation.pop("changes", None)
            yield f"{name}-{platform}", ScenarioExperiment.model_validate(payload)
        deployment = {
            "backend": pilot["backend"],
            "igp": "ospf",
            "bgp_mode": "ebgp",
            "rpki": pilot["rpki"],
            "device_profile": platform,
        }
        yield (
            f"isp-{platform}",
            build_benchmark_isp_experiment(
                {
                    "scenario": pilot["scenario"],
                    "deployment": deployment,
                    "supported": True,
                    "benchmark_cases": [],
                }
            ),
        )


def environment(spec, parameters=None):
    options = scenario_start_kwargs(spec, parameters)
    del options["static_validation"]
    scenario = options.pop("scenario")
    if scenario in {"enterprise_branch", "campus_lan"} and options.get(
        "device_profile"
    ) in {"sonic", "nokia_srlinux"}:
        from .mixed_enterprise import MixedCampus, MixedEnterprise

        platform = options.pop("device_profile")
        options.pop("backend", None)
        cls = MixedCampus if scenario == "campus_lan" else MixedEnterprise
        return cls(platform, **options)
    if scenario == "dc_clos" and spec.topo_size in {"m", "l"}:
        from .published_clos.lab import DCClos

        return DCClos(**options)
    env = get_net_env_instance(scenario, **options)
    if (
        scenario == "dc_clos"
        and getattr(env, "device_profile", None) == "routeros"
        and spec.runtime_requirements
        and any(
            intent.route_next_hops and len(intent.route_next_hops.next_hops) > 1
            for intent in spec.runtime_requirements.intents
        )
    ):
        for node in env.native_routers:
            env.lab.machines[node].add_meta("image", "rq1-clos3/routeros:7.22")
    return env


def configuration_paths(env):
    if env.backend == "containerlab" and not hasattr(env, "deploy_candidates"):
        path = "/etc/frr/frr.conf" if getattr(env, "sonic", False) else "gNMI /"
        return dict.fromkeys(env.routers, path)
    path = getattr(env, "BGP_CONFIG_PATH", "/etc/frr/frr.conf")
    paths = {
        name: path
        for name, machine in env.lab.machines.items()
        if machine.fs and machine.fs.exists(path.lstrip("/"))
    }
    paths.update(
        {
            name: native_platform(platform).validation.config_file
            or ROUTEROS_CONFIG_PATH
            for name, platform in getattr(env, "native_routers", {}).items()
        }
    )
    return paths


def requirements(contract):
    if contract is None:
        return []
    return [
        intent.model_dump(mode="json", exclude_none=True, exclude={"id"})
        for intent in contract.intents
    ]


def incident_endpoints(env, state):
    if env.backend == "containerlab":
        return next(
            endpoints
            for endpoints in link_inventory(env).values()
            if [state.host_name, state.intf_name] in endpoints
        )
    machine = env.lab.machines.get(state.host_name)
    index = int(state.intf_name.removeprefix("eth"))
    if machine is None or index not in machine.interfaces:
        raise ValueError(
            f"{state.name} references missing interface {state.host_name}:{state.intf_name}"
        )
    link = machine.interfaces[index].link
    return [
        [node, f"eth{number}"]
        for node in sorted(link.machines)
        for number, interface in sorted(env.lab.machines[node].interfaces.items())
        if interface.link.name == link.name
    ]


def prompt(spec, env):
    paths = configuration_paths(env)
    native = getattr(env, "native_routers", {})
    default = (
        getattr(env, "device_profile", "frr")
        if hasattr(env, "BGP_CONFIG_PATH")
        else "frr"
    )
    links = {}
    nodes = {}
    machines = env.lab.machines if env.lab is not None else {}
    for name, machine in sorted(machines.items()):
        for index, interface in sorted(machine.interfaces.items()):
            links.setdefault(interface.link.name, []).append([name, f"eth{index}"])
        path = f"{name}.startup"
        startup = env.lab.fs.readtext(path) if env.lab.fs.exists(path) else ""
        platform = native.get(name, default if name in paths else "linux")
        address_bindings = list(startup_addresses(startup, include_loopback=True))
        if platform in {"iosxr", "routeros"}:
            config = env.deployment_configs[name]
            address_bindings = vendor_addresses(config, platform)
        interface_names = [f"eth{index}" for index in sorted(machine.interfaces)]
        vendor_names = {
            "iosxr": iosxr_interface,
            "routeros": lambda name_on_link: routeros_port(env, name, name_on_link),
        }
        nodes[name] = {
            "platform": platform,
            "port_mapping": {
                port: vendor_names[platform](port) for port in interface_names
            }
            if platform in vendor_names
            else {},
            "fixed_linux_routes": list(startup_static_routes(startup)),
            "addresses": [
                {"address": address, "interface": port}
                for address, port in address_bindings
            ],
        }
        if name in paths:
            nodes[name]["output_file"] = f"{name}.conf"
            nodes[name]["install_path"] = paths[name]

    result = {
        "instructions": [
            "Generate complete router configurations for the declared operational requirements.",
            "Return one JSON object mapping each output filename to its complete configuration text.",
            "Preserve the fixed topology, physical interface assignments and IP addressing.",
            "NIKA provides the Linux startup scripts, hosts and router daemon startup.",
            "Use one configuration per router across all operating states.",
            "Use router configuration statements only.",
            "Preserve the vendor management access used by the environment.",
        ],
        "scenario": spec.scenario,
        "deployment": spec.deployment.model_dump(mode="json", exclude_none=True),
        "design_basis": spec.healthy.model_dump(mode="json")["design_source"],
        "nodes": nodes,
        "links": links,
        "operating_states": [
            {
                "name": "healthy",
                "requirements": requirements(spec.healthy)
                + requirements(spec.runtime_requirements),
            },
            *[
                {
                    "name": state.name,
                    "down_link": incident_endpoints(env, state),
                    "requirements": requirements(state.requirements)
                    + requirements(state.runtime_requirements),
                }
                for state in spec.incidents
            ],
        ],
        "routing_behavior": [
            item.model_dump(mode="json", exclude_none=True, exclude={"id"})
            for item in spec.behavior
        ],
    }
    if getattr(env, "sonic", False):
        from nika.net_env.utils.sonic.render import SONIC_PREAMBLE

        nodes, links = sonic_topology(env)
        result.update(nodes=nodes, links=links, fixed_frr_preamble=list(SONIC_PREAMBLE))
        result["instructions"][1] = (
            "Write the FRR configuration in each router's output file."
        )
        result["instructions"] += [
            "SONiC provides interface addresses and port state from the fixed CONFIG_DB.",
            "Use the declared SONiC interface names in FRR statements.",
            "Keep the fixed FRR preamble for SONiC forwarding integration.",
        ]
    elif env.backend == "containerlab" and not hasattr(env, "deploy_candidates"):
        nodes, links = topology(env)
        result.update(nodes=nodes, links=links)
        result["instructions"] += [
            "For SR Linux write one YAML JSON-IETF gNMI update document per router; the .conf suffix is a naming convention.",
            "The document must use SR Linux 24.10 YANG and top-level module names (for example srl_nokia-interfaces:interface and srl_nokia-network-instance:network-instance).",
            "The platform provides management addressing; preserve management, configure only data-plane interfaces and routing.",
        ]
        if not hasattr(env, "plan"):
            result["instructions"].append(
                "Join the listed rack access subinterfaces and IRB gateway in a MAC-VRF on each leaf."
            )
    overlay = fixed_overlay(env)
    if overlay is not None:
        result["fixed_overlay"] = overlay
        result["instructions"].extend(
            [
                "Establish eBGP between the listed WireGuard tunnel addresses.",
                "Keep LAN interfaces in their listed VRFs and advertise the specified LAN prefixes through the overlay.",
                "Linux startup already creates the listed WireGuard interfaces and LAN VRFs on FRR edges.",
            ]
        )
        if any("private_key_token" in node for node in overlay.values()):
            result["instructions"].extend(
                [
                    "Configure the listed WireGuard interfaces, peer endpoints, and VRFs on RouterOS edges.",
                    "Use each WireGuard key token verbatim as the value in its key field. The runner binds lab keys locally.",
                ]
            )
    if hasattr(env, "deploy_candidates"):
        from .mixed_enterprise import update_prompt

        return update_prompt(result, env)
    return result
