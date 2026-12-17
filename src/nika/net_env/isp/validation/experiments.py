"""Compile benchmark-selected ISP profiles into the shared routing workflow.

Original topology, protocol and prefix ownership define link-state paths. The shared
NetComplete workflow completes link metrics and supported AS-local import policies.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from pathlib import Path
from typing import Any

from nika.net_env.experiment_spec import (
    RoutingModel,
    ScenarioDeployment,
    ScenarioExperiment,
)
from nika.net_env.isp.identity import (
    is_isp_base_topology,
    is_isp_scenario,
    isp_topo_from_scenario,
)
from nika.net_env.isp.validation.design import (
    IspRoutingDesign,
    announcement_controls,
    rr_controls,
)
from nika.net_env.net_env_pool import list_all_net_envs, resolve_scenario_backend
from nika.net_env.offline import load_offline_net_env
from nika.net_env.routing.igp.config import DEFAULT_IGP
from nika.net_env.routing_checks import (
    build_failure_checks,
    collect_failure_probes,
    requires_ibgp_transport,
)
from nika.net_env.synthesis.completion import (
    BgpAsImportCompletion,
    IsisLevelCompletion,
    OspfAreaCompletion,
)
from nika.net_env.synthesis.requirements import (
    BgpAsSelectionRequirement,
    default_as_selections,
)
from nika.platforms.registry import (
    SUPPORTED_BACKEND_PROFILE_PAIRS,
    default_device_profile,
)

_NATIVE_FAULT_LIMITATION = (
    "Native ISP vendor profiles have native fault bindings only for link_down"
)


def _profile_limitations(deployment, features):
    reasons = []
    if (
        deployment["backend"],
        deployment["device_profile"],
    ) not in SUPPORTED_BACKEND_PROFILE_PAIRS:
        reasons.append(
            "Native ISP vendor observation and configuration analysis remain required"
        )
    if deployment["device_profile"] in {"iosxr", "routeros"} and (
        deployment["igp"] not in {"ospf", "isis"}
        or deployment["bgp_mode"] not in {"none", "ibgp_rr", "ebgp"}
    ):
        reasons.append(
            "Native ISP vendor profiles require a supported IGP (OSPF or IS-IS) "
            "and BGP mode"
        )
    if features and (
        not set(features) <= {"rpki", "rtbh"}
        or deployment["device_profile"] != "frr"
        or deployment["backend"] != "kathara"
    ):
        reasons.append("Policy semantics require separate coverage")
    return reasons


def _isp_profile(scenario, options, *, fixed_profiles):
    """Resolve the deployed protocols, including any fixed by a constructor."""
    backend = resolve_scenario_backend(
        scenario, backend=options.get("backend"), default_when_ambiguous="kathara"
    )
    default_device = default_device_profile(backend)
    device = options.get("device_profile") or default_device
    deployment = dict(
        igp=options.get("igp") or DEFAULT_IGP,
        bgp_mode=options.get("bgp_mode") or "none",
        backend=backend,
        device_profile=device,
        rpki=bool(options.get("rpki")),
    )
    features = set()
    if fixed_profiles is not None:
        binding = scenario, backend, device
        if binding not in fixed_profiles:
            fixed_profiles[binding] = load_offline_net_env(
                scenario, backend=backend, device_profile=device
            )
        fixed = fixed_profiles[binding]
        deployment.update(igp=fixed.igp, bgp_mode=fixed.bgp_mode, rpki=fixed.rpki)
        if getattr(fixed, "rtbh", False):
            features.add("rtbh")
    if deployment["rpki"]:
        features.add("rpki")

    parts = [scenario, deployment["igp"], deployment["bgp_mode"], backend]
    if device != default_device:
        parts.append(device)
    reasons = _profile_limitations(deployment, features)
    return "--".join(parts), {
        "scenario": scenario,
        "deployment": deployment,
        "features": sorted(features),
        "supported": not reasons,
        "limitations": reasons,
        "benchmark_cases": [],
    }


def isp_catalog_profiles():
    """Inventory registered defaults independently of benchmark selection."""
    from nika.net_env.isp.identity import is_isp_named_special

    profiles = {}
    for scenario, registration in sorted(list_all_net_envs().items()):
        if is_isp_scenario(scenario):
            key, profile = _isp_profile(
                scenario,
                registration.deploy_defaults or {},
                fixed_profiles={} if is_isp_named_special(scenario) else None,
            )
            profile["source"] = "registered-default"
            profiles[key] = profile
    return profiles


def isp_profiles_from_rows(
    manifest_rows: Iterable[tuple[Path | str, Iterable[dict[str, Any]]]],
):
    """Deduplicate actual deployment profiles and retain benchmark provenance."""
    registered = list_all_net_envs()
    profiles = {}
    fixed_profiles = {}
    for manifest, rows in manifest_rows:
        for row in rows:
            scenario = row["scenario"]
            if not is_isp_scenario(scenario):
                continue
            defaults = registered[scenario].deploy_defaults or {}
            resolve_fixed = row.get("igp") is None or row.get("bgp_mode") is None
            key, candidate = _isp_profile(
                scenario,
                {**defaults, **row},
                fixed_profiles=fixed_profiles if resolve_fixed else None,
            )
            profile = profiles.setdefault(key, candidate)
            if profile["deployment"] != candidate["deployment"]:
                raise ValueError(
                    f"Conflicting device or policy variants for benchmark profile {key}"
                )
            provenance = {
                "manifest": str(manifest),
                "failure": row["failure"],
                "inject": row["inject"],
            }
            if provenance not in profile["benchmark_cases"]:
                profile["benchmark_cases"].append(provenance)
            if (
                profile["deployment"]["device_profile"] in {"iosxr", "routeros"}
                and row["failure"] != "link_down"
                and _NATIVE_FAULT_LIMITATION not in profile["limitations"]
            ):
                profile["limitations"].append(_NATIVE_FAULT_LIMITATION)
                profile["supported"] = False
    return dict(sorted(profiles.items()))


def _resolve_design(profile, bgp_selections):
    """Validate the deployment and selection requirements before building the graph."""
    if not profile["supported"]:
        raise ValueError(
            "Unsupported benchmark profile: " + "; ".join(profile["limitations"])
        )
    scenario = profile["scenario"]
    deployment = ScenarioDeployment.model_validate(profile["deployment"])
    if deployment.device_profile in {"iosxr", "routeros"}:
        limitations = _profile_limitations(
            deployment.model_dump(), profile.get("features", ())
        )
        if limitations:
            raise ValueError("Unsupported benchmark profile: " + "; ".join(limitations))
        unsupported_faults = {
            case["failure"]
            for case in profile["benchmark_cases"]
            if case["failure"] != "link_down"
        }
        if unsupported_faults:
            raise ValueError(
                "Native ISP experiment needs native fault bindings for: "
                + ", ".join(sorted(unsupported_faults))
            )
    # Controls are authored on NIKA's rendering and bound to netlab output later.
    options = deployment.model_dump(exclude_none=True)
    if (
        deployment.backend == "kathara"
        and deployment.device_profile == "frr"
        and is_isp_base_topology(scenario)
    ):
        from nika.net_env.isp.kathara.lab import FrrRoutingDesign

        options.pop("backend")
        env = FrrRoutingDesign(
            topo=isp_topo_from_scenario(scenario), scenario_id=scenario, **options
        )
    else:
        # Fixed scenarios bind their own policies. Native controls read device configs.
        from nika.net_env.isp.environment import IspEnvironment

        env = load_offline_net_env(scenario, **options, rendered=False)
        if not isinstance(env, IspEnvironment):
            raise ValueError(f"No ISP routing design for {scenario}")
    plan = env.plan
    if bgp_selections is None:
        bgp_selections = default_as_selections(env.bgp_plan)
    if bgp_selections and env.bgp_mode != "ebgp":
        raise ValueError("AS import completion requires a fixed eBGP sketch")
    from nika.net_env.routing.bgp.policy import fixed_policy_prefixes

    if bgp_selections and not fixed_policy_prefixes(env.bgp_plan).isdisjoint(
        r.prefix for r in bgp_selections
    ):
        raise ValueError(
            "AS import completion cannot replace fixed security prefix policies"
        )
    if (
        plan.igp not in {"ospf", "isis"}
        or (
            env.backend != "kathara"
            and env.device_profile not in {"nokia_srlinux", "sonic"}
        )
        or env.bgp_mode not in {"none", "ebgp", "ibgp_rr"}
    ):
        raise ValueError(
            "Benchmark routing adapter requires a supported ISP protocol/backend combination"
        )
    return deployment, env, bgp_selections


def build_benchmark_isp_experiment(
    profile, *, bgp_selections: tuple[BgpAsSelectionRequirement, ...] | None = None
) -> ScenarioExperiment:
    """Resolve healthy and link-loss expectations from the fixed original graph."""
    deployment, env, bgp_selections = _resolve_design(profile, bgp_selections)
    scenario, cases = profile["scenario"], profile["benchmark_cases"]
    design = IspRoutingDesign(
        env,
        scenario,
        cases,
        preserve_ibgp_transport=requires_ibgp_transport(cases),
        extra_probe_builder=collect_failure_probes,
    )
    behavior, fault_checks = build_failure_checks(design, cases, bgp_selections)
    controls = [announcement_controls(design, bgp_selections)]
    if env.bgp_mode == "ibgp_rr":
        controls.append(rr_controls(env, design.healthy))
    complete = (
        partial(IsisLevelCompletion, kind="isis_level", level=2)
        if env.plan.igp == "isis"
        else partial(OspfAreaCompletion, kind="ospf_area", area=0)
    )
    completion = complete(
        routers=tuple(sorted(design.nodes)),
        requirements=tuple(r.id for r in behavior),
        parallel_links="equal_cost",
    )
    if bgp_selections:
        # Selection requirements precede synthesis and remain the independent
        # oracles for both concrete-config analysis and native execution.
        behavior = (*behavior, *bgp_selections)
        completion = (
            completion,
            BgpAsImportCompletion(
                kind="bgp_as_imports",
                requirements=tuple(r.id for r in bgp_selections),
            ),
        )
    routing_models: dict[str, RoutingModel] = {
        "iosxr": "iosxr-isp",
        "routeros": "routeros-isp",
        "nokia_srlinux": "srl-isp",
        "sonic": "sonic",
    }
    return ScenarioExperiment(
        scenario=scenario,
        routing_model=routing_models.get(
            env.device_profile, "frr-isis" if env.plan.igp == "isis" else "frr"
        ),
        solver_timeout_sec=900,
        deployment=deployment,
        healthy=design.healthy,
        behavior=behavior,
        completion=completion,
        incidents=(design.outage_incident(),),
        failure_checks=fault_checks,
        counterexamples=tuple(static for static, _ in controls),
        runtime_counterexamples=tuple(runtime for _, runtime in controls),
    )
