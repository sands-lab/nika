"""SR Linux ISP designs share metric completion and original behavioral controls."""

import pytest

from nika.failures.rca.inventory import load_offline_net_env
from nika.net_env.isp.igp.plan import active_igp_links
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.benchmark_routing import (
    build_benchmark_isp_experiment,
    isp_catalog_profiles,
)
from tests.nika.validation.routing_profiles import BENCHMARK_PROFILES, benchmark_design

NATIVE = {
    k: v
    for k, v in BENCHMARK_PROFILES.items()
    if v["deployment"]["device_profile"] == "nokia_srlinux"
}


@pytest.mark.contract
@pytest.mark.parametrize("key", NATIVE)
def test_native_isp_metric_binding_and_controls_preserve_original_sketch(key):
    profile = NATIVE[key]
    spec = benchmark_design(key)
    options = spec.deployment.model_dump(exclude_none=True)
    original = load_offline_net_env(spec.scenario, **options)
    field = "isis_metrics" if original.igp == "isis" else "ospf_costs"
    value = "metric" if original.igp == "isis" else "cost"
    parameters = {
        field: [
            {"node": node, "interface": iface, value: 3}
            for edge in active_igp_links(original.plan)
            for node, iface in [
                (edge.endpoint_a, edge.iface_a),
                (edge.endpoint_b, edge.iface_b),
            ]
        ]
    }
    candidate = get_net_env_instance(
        spec.scenario, **options, routing_parameters=parameters
    )
    assert candidate.bgp_plan == original.bgp_plan
    assert all(e.metric == 3 for e in active_igp_links(candidate.plan))
    assert [
        (e.link_id, e.endpoint_a, e.endpoint_b, e.address_a, e.address_b)
        for e in candidate.plan.links
    ] == [
        (e.link_id, e.endpoint_a, e.endpoint_b, e.address_a, e.address_b)
        for e in original.plan.links
    ]
    resolved = resolve_routing_requirements(spec, original)
    assert any(i.route_next_hops for i in resolved.healthy.intents)
    # Static controls mutate the design rendering Batfish parses, never the
    # SR Linux tree; native runtime controls keep SR Linux commands.
    static = [m.old for m in spec.counterexamples] + [
        old for f in spec.failure_checks for old, _ in f.static_edits.values()
    ]
    assert static and not any("srl_nokia" in t or "ip-prefix:" in t for t in static)
    assert all(c.commands[0] == "enter candidate" for c in spec.runtime_counterexamples)
    originals = {
        (c["failure"], tuple(sorted(c["inject"].items())))
        for c in profile["benchmark_cases"]
    }
    assert all(
        (f.failure, tuple(sorted(f.params.items()))) in originals
        for f in spec.failure_checks
    )


@pytest.mark.contract
def test_isp_catalog_profiles_cover_registered_defaults():
    from nika.net_env.isp.identity import is_isp_scenario
    from nika.net_env.net_env_pool import list_all_net_envs

    catalog = isp_catalog_profiles()
    assert {p["scenario"] for p in catalog.values()} == {
        n for n in list_all_net_envs() if is_isp_scenario(n)
    }
    profile = catalog["isp_aarnet--isis--none--kathara"]
    assert not profile["benchmark_cases"]
    spec = build_benchmark_isp_experiment(profile)
    assert spec.scenario == "isp_aarnet"
    assert spec.deployment.igp == "isis"
    assert spec.completion.kind == "isis_level"


@pytest.mark.unit
def test_moved_ospf_area_is_a_failed_adjacency_but_unreadable_state_is_an_error(
    monkeypatch,
):
    import json

    from nika.net_env import srl_validation
    from nika.probes.collection import CommandResult, VerifyCollection

    spec = benchmark_design("isp_dfn-bwin--ospf--none--containerlab")
    env = load_offline_net_env(
        spec.scenario, **spec.deployment.model_dump(exclude_none=True)
    )
    intent = next(i for i in spec.healthy.intents if i.adjacency)
    contract = spec.healthy.model_copy(update={"intents": (intent,)})
    instance = {"name": "default", "area": [{"area-id": "0.0.0.66", "interface": []}]}

    def observe(runtime, commands):
        (query,) = commands
        state = {"protocols": {"ospf": {"instance": [instance]}}}
        result = CommandResult(json.dumps({"network-instance": [state]}), 0)
        return VerifyCollection({(query.node, query.command): result}, [query.node], 0)

    monkeypatch.setattr(srl_validation, "collect_verify_commands", observe)

    def status():
        report = srl_validation.verify_srl_contract(
            None, contract=contract, plan=env.plan
        )
        return report.results[0].status

    assert status() == "failed"
    del instance["area"]
    assert status() == "error"
