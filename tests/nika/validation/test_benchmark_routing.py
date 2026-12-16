"""Benchmark profile preservation and routing requirement regression checks."""

import json
from copy import deepcopy

import pytest
import yaml

from nika.config import BENCHMARK_DIR
from nika.failures.rca.inventory import load_offline_net_env
from nika.net_env.isp.igp.plan import active_igp_links
from nika.net_env.isp.kathara.intents import verify_isp_contract
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.synthesis.requirements import (
    BgpAsSelectionRequirement,
    resolve_routing_requirements,
)
from nika.probes.collection import CommandResult, VerifyCollection
from nika.workflows.validation.benchmark_routing import (
    benchmark_isp_profiles,
    build_benchmark_isp_experiment,
)
from tests.nika.validation.routing_profiles import BENCHMARK_PROFILES, benchmark_design
from tests.support.scenario_validation import assert_scenario_acceptance


def _validate_routing(spec, tmp_path, netcomplete_image, batfish_verifier):
    from nika.workflows.validation.scenario import validate_scenario_design

    summary = validate_scenario_design(
        spec,
        tmp_path,
        runtime=True,
        image=netcomplete_image,
        batfish_verifier=batfish_verifier,
    )
    assert_scenario_acceptance(spec, summary, tmp_path, runtime=True)
    return summary


@pytest.fixture(scope="module")
def working_profiles():
    return benchmark_isp_profiles([BENCHMARK_DIR / "working/cases.yaml"])


@pytest.mark.contract
def test_max_prefix_impact_includes_exits_only_when_last_as_session_is_lost():
    profile = deepcopy(BENCHMARK_PROFILES["isp_abilene--ospf--ebgp--kathara"])
    # One receiver has two neighbors. Repeating a target must not hide the other.
    for peer, address in (
        ("losang", "10.0.0.21"),
        ("kscyng", "10.0.0.19"),
        ("losang", "10.0.0.21"),
    ):
        profile["benchmark_cases"].append(
            {
                "failure": "bgp_max_prefix_exceeded",
                "inject": dict(
                    receiver_name="hstnng",
                    peer_name=peer,
                    neighbor_ip=address,
                    flood_count="120",
                ),
            }
        )
    spec = build_benchmark_isp_experiment(profile)
    faults = {f.name: f for f in spec.failure_checks}
    assert len(faults) == len(spec.failure_checks)
    assert faults["benchmark-max-prefix-hstnng"].params["peer_name"] == "losang"
    redundant = [
        f for f in spec.failure_checks if f.params.get("receiver_name") == "hstnng"
    ]
    assert [f.params["peer_name"] for f in redundant] == ["losang", "kscyng"]
    for fault in redundant:
        ids = fault.expected_failed_ids
        assert len(ids) == 2 and all(
            i.startswith("adj.bgp.") and fault.params["peer_name"] in i for i in ids
        )
    sole = faults["benchmark-max-prefix-iplsng"].expected_failed_ids
    assert set(sole) == {
        "adj.bgp.iplsng.kscyng.10-0-0-23",
        "adj.bgp.kscyng.iplsng.10-0-0-22",
        *(
            f"exit.as65002.198.51.102.0-24.{node}"
            for node in ("dnvrng", "kscyng", "losang", "snvang", "sttlng")
        ),
        *(
            f"exit.as65003.198.51.101.0-24.{node}"
            for node in ("chinng", "iplsng", "nycmng")
        ),
        # The session also carries the customer route to its only partner AS.
        "customer.nycmng.kscyng",
    }
    profile["benchmark_cases"][-1]["inject"]["neighbor_ip"] = "192.0.2.1"
    with pytest.raises(ValueError, match=r"Unknown max-prefix session.*192\.0\.2\.1"):
        build_benchmark_isp_experiment(profile)


@pytest.mark.e2e
@pytest.mark.parametrize("scenario", ["isp_dfn-bwin", "isp_di-yuan", "isp_pdh"])
def test_srl_isis_and_as_import_completion(
    scenario, tmp_path, netcomplete_image, batfish_verifier
):
    profile = deepcopy(BENCHMARK_PROFILES[f"{scenario}--ospf--ebgp--containerlab"])
    # This is an explicit protocol variant, not a rewritten benchmark task.
    profile["deployment"]["igp"] = "isis"
    profile["benchmark_cases"] = []
    spec = build_benchmark_isp_experiment(profile)
    assert tuple(stage.kind for stage in spec.completion) == (
        "isis_level",
        "bgp_as_imports",
    )
    summary = _validate_routing(spec, tmp_path, netcomplete_image, batfish_verifier)
    assert set(summary["synthesis"]["parameters"]) == {"isis_metrics", "bgp_imports"}
    assert summary["counterexamples"]["business-withdrawal"]["status"] == (
        "rejected-in-runtime"
    )


@pytest.mark.e2e
@pytest.mark.parametrize(
    "scenario,backend,suffixes,as65001_order,as65002_order",
    [
        pytest.param(
            "isp_abilene",
            "kathara",
            (101, 102),
            (65002, 65003),
            (65001, 65003),
            id="isp_abilene-kathara",
        ),
        pytest.param(
            "isp_geant",
            "kathara",
            (101,),
            (65002,),
            (65001,),
            id="isp_geant-kathara",
        ),
        pytest.param(
            "isp_dfn-bwin",
            "containerlab",
            (101, 102),
            (65002, 65003),
            (65001, 65003),
            id="isp_dfn-bwin-containerlab",
        ),
    ],
)
def test_as_import_and_igp_completion_preserve_benchmark_failures(
    scenario,
    backend,
    suffixes,
    as65001_order,
    as65002_order,
    tmp_path,
    netcomplete_image,
    batfish_verifier,
):
    profile = BENCHMARK_PROFILES[f"{scenario}--ospf--ebgp--{backend}"]
    # Abilene and DFN-BWIN prefer a transit AS over the direct origin AS.
    # This requires synthesized policy to override ordinary AS-path length.
    selections = tuple(
        BgpAsSelectionRequirement(
            kind="bgp_as_selection",
            id=f"exit.as65001.prefix{suffix}",
            asn=65001,
            prefix=f"198.51.{suffix}.0/24",
            candidates=as65001_order,
        )
        for suffix in suffixes
    )
    selections += (
        BgpAsSelectionRequirement(
            kind="bgp_as_selection",
            id="exit.as65002.prefix100",
            asn=65002,
            prefix="198.51.100.0/24",
            candidates=as65002_order,
        ),
    )
    spec = build_benchmark_isp_experiment(profile, bgp_selections=selections)
    # Composition and the new behavior survive persisted experiment inputs.
    spec = type(spec).model_validate_json(spec.model_dump_json())
    summary = _validate_routing(spec, tmp_path, netcomplete_image, batfish_verifier)
    assert summary["synthesis"]["kind"] == "composite"
    assert summary["synthesis"]["parameters"]["bgp_imports"] > 1
    assert (
        summary["counterexamples"]["business-withdrawal"]["status"]
        == "rejected-in-runtime"
    )
    withdrawal = json.loads(
        (tmp_path / "runtime-counterexample-business-withdrawal-0.json").read_text()
    )
    assert any(
        r["intent"].startswith("exit.as65002.prefix100.") and r["status"] == "failed"
        for r in withdrawal["results"]
    )
    solved = json.loads((tmp_path / "routing-parameters.json").read_text())
    # Every physical ingress from one neighboring AS shares the AS solution.

    env = load_offline_net_env(
        scenario, **spec.deployment.model_dump(exclude_none=True)
    )
    remote_asns = {
        (s.local_device, s.remote_ip): (s.local_asn, s.remote_asn)
        for s in env.bgp_plan.sessions
    }
    by_as = {}
    for policy in solved["bgp_imports"]:
        remote = remote_asns[policy["node"], policy["neighbor"]]
        assert by_as.setdefault(remote, policy["terms"]) == policy["terms"]


@pytest.mark.contract
def test_as_import_completion_keeps_special_policy_scope_explicit(working_profiles):
    profile = working_profiles["isp_abilene_ebgp_rpki--ospf--ebgp--kathara"]
    selection = BgpAsSelectionRequirement(
        kind="bgp_as_selection",
        id="exit.original",
        asn=65001,
        prefix="203.0.113.0/24",
        candidates=(65002,),
    )
    with pytest.raises(ValueError, match="fixed security prefix policies"):
        build_benchmark_isp_experiment(profile, bgp_selections=(selection,))


@pytest.mark.contract
@pytest.mark.parametrize("inventory", ["benchmark", "catalogue"])
def test_default_completion_covers_routing_capabilities(inventory, subtests):
    from nika.net_env.isp.bgp.policy import fixed_policy_prefixes
    from nika.workflows.validation.benchmark_routing import isp_catalog_profiles

    profiles = (
        isp_catalog_profiles() if inventory == "catalogue" else BENCHMARK_PROFILES
    )
    completed_bgp = False
    for key, profile in profiles.items():
        with subtests.test(profile=key):
            spec = (
                benchmark_design(key)
                if inventory == "benchmark"
                else build_benchmark_isp_experiment(profile)
            )
            # A partition may change connectivity between the original probe pairs.
            probes = {i.id for i in spec.healthy.intents if i.id.startswith("reach.")}
            for incident in spec.incidents:
                assert {
                    i.id
                    for i in incident.requirements.intents
                    if i.id.startswith("reach.")
                } == probes, key
            if spec.deployment.bgp_mode != "ebgp":
                assert not isinstance(spec.completion, tuple)
                continue
            env = load_offline_net_env(
                spec.scenario, **spec.deployment.model_dump(exclude_none=True)
            )
            selections = [r for r in spec.behavior if r.kind == "bgp_as_selection"]
            assert selections
            assert {r.prefix for r in selections}.isdisjoint(
                fixed_policy_prefixes(env.bgp_plan)
            )
            assert isinstance(spec.completion, tuple)
            assert set(spec.completion[1].requirements) == {r.id for r in selections}
            resolved = resolve_routing_requirements(spec, env)
            assert {
                i.id
                for i in resolved.healthy.intents
                if i.bgp_route and i.id.startswith("exit.")
            }
            completed_bgp = True
    assert completed_bgp


@pytest.mark.contract
def test_as_selection_predicates_follow_original_order_before_synthesis():
    profile = BENCHMARK_PROFILES["isp_abilene--ospf--ebgp--kathara"]
    env = load_offline_net_env(profile["scenario"], **profile["deployment"])
    for order in ((65002, 65003), (65003, 65002)):
        requirement = BgpAsSelectionRequirement(
            kind="bgp_as_selection",
            id="exit.original",
            asn=65001,
            prefix="198.51.102.0/24",
            candidates=order,
        )
        original = build_benchmark_isp_experiment(
            profile, bgp_selections=(requirement,)
        )
        resolved = resolve_routing_requirements(original, env)
        checks = [
            i for i in resolved.healthy.intents if i.id.startswith("exit.original.")
        ]
        assert {i.bgp_route.node for i in checks} == {
            n.device_name for n in env.bgp_plan.nodes if n.asn == requirement.asn
        }
        assert {i.bgp_route.exit_asn for i in checks} == {order[0]}


@pytest.mark.contract
def test_benchmark_profiles_preserve_protocol_and_backend_choices():
    profiles = benchmark_isp_profiles(
        [
            BENCHMARK_DIR / "working/cases.yaml",
            BENCHMARK_DIR / "working/pool/isp_janos-us/ospf_area_misconfiguration.yaml",
            BENCHMARK_DIR / "releases/0.2.0/dev.yaml",
            BENCHMARK_DIR / "releases/0.2.0/test.yaml",
        ]
    )
    native = next(
        profile
        for profile in profiles.values()
        if profile["deployment"]["backend"] == "containerlab"
        and profile["deployment"]["device_profile"] == "nokia_srlinux"
        and profile["deployment"]["igp"] == "isis"
        and profile["deployment"]["bgp_mode"] == "ibgp_rr"
    )
    assert native["supported"]
    assert build_benchmark_isp_experiment(native).routing_model == "srl-isp"
    fixed = profiles["isp_abilene_ebgp_rpki--ospf--ebgp--kathara"]
    assert fixed["deployment"]["rpki"] is True
    assert fixed["features"] == ["rpki"]
    assert fixed["supported"]
    assert build_benchmark_isp_experiment(fixed).failure_checks[0].static_edits
    # This topology retains intermediate paths after its anchor is isolated.
    profile = profiles["isp_janos-us--ospf--none--kathara"]
    spec = build_benchmark_isp_experiment(profile)
    assert spec.deployment.igp == "ospf"
    assert spec.deployment.bgp_mode == "none"
    assert spec.deployment.backend == "kathara"
    assert spec.completion.kind == "ospf_area"

    resolved = resolve_routing_requirements(
        spec,
        load_offline_net_env(
            spec.scenario, **spec.deployment.model_dump(exclude_none=True)
        ),
    )
    assert any(
        f.failure == "ospf_area_misconfiguration"
        and any(
            case["failure"] == f.failure and case["inject"] == f.params
            for case in profile["benchmark_cases"]
        )
        for f in spec.failure_checks
    )
    assert set(spec.runtime_counterexamples[0].expected_failed_ids) <= {
        i.id for i in resolved.healthy.intents
    }
    # Isolating the anchor must not imply that every intermediate route disappears.
    fault = resolved.failure_checks[0]
    surviving = {
        i.id: i.route_next_hops for i in fault.requirements.intents if i.route_next_hops
    }
    unchanged = {
        i.id
        for i in resolved.healthy.intents
        if i.route_next_hops and i.route_next_hops == surviving.get(i.id)
    }
    assert unchanged
    assert set(fault.expected_failed_ids).isdisjoint(unchanged)


@pytest.mark.unit
@pytest.mark.parametrize(
    "address,status", [("10.0.0.1", "passed"), ("10.0.1.1", "failed")]
)
@pytest.mark.parametrize("router_id", ["192.0.2.2", "10.0.0.1"])
def test_ospf_runtime_distinguishes_parallel_links(address, status, router_id):
    from nika.net_env.contract import (
        AdjacencyExpectation,
        ValidationContract,
        ValidationIntent,
    )

    intent = ValidationIntent(
        id="adj",
        description="The specified parallel link must form a full adjacency.",
        property="adjacency",
        expected="established",
        adjacency=AdjacencyExpectation(
            protocol="ospf",
            local_node="r1",
            remote_node="r2",
            local_address="10.0.0.0",
            remote_address=address,
            local_router_id="192.0.2.1",
            remote_router_id=router_id,
        ),
    )
    contract = ValidationContract(
        contract_id="parallel",
        scenario="isp",
        design_source={"basis": "declared parallel point-to-point links"},
        intents=(intent,),
    )
    output = f"{router_id} 1 Full/DR 00:00:30 10.0.0.1 eth0\n{router_id} 1 Init/DROther 00:00:30 10.0.1.1 eth1\n"
    runtime = VerifyCollection(
        {("r1", "vtysh -c 'show ip ospf neighbor'"): CommandResult(output, 0)},
        ["r1"],
        0,
    )
    report = verify_isp_contract(runtime, contract=contract, plan=None)
    assert report.results[0].status == status


@pytest.mark.unit
@pytest.mark.parametrize("present", [False, True])
def test_runtime_bgp_presence_and_origin(present):
    from nika.net_env.contract import (
        BgpRouteExpectation,
        ValidationContract,
        ValidationIntent,
    )
    from nika.net_env.isp.verify_support import intent_command

    intent = ValidationIntent(
        id="origin",
        description="Accept the declared route presence and originating AS.",
        property="bgp_route",
        expected="selected" if present else "absent",
        bgp_route=BgpRouteExpectation(
            node="r1",
            prefix="198.51.100.0/24",
            present=present,
            origin_asn=65001 if present else None,
        ),
    )
    contract = ValidationContract(
        contract_id="origin",
        scenario="isp",
        design_source={"basis": "fixed origin authorization"},
        intents=(intent,),
    )
    request = intent_command(intent)
    output = {"paths": [{"bestpath": True, "path": "65000 65001"}]} if present else {}
    observations = VerifyCollection(
        {(request.node, request.command): CommandResult(json.dumps(output), 0)},
        ["r1"],
        0,
    )
    result = verify_isp_contract(observations, contract=contract, plan=None).results[0]
    assert result.status == "passed"
    assert result.evidence["observed_present"] == present


@pytest.mark.contract
@pytest.mark.parametrize(
    "scenario", ["isp_abilene_ebgp_rtbh", "isp_dfn-bwin_ebgp_rtbh"]
)
def test_rtbh_echo_requirement_names_the_original_active_endpoint(
    scenario, working_profiles
):
    profile = working_profiles[f"{scenario}--ospf--ebgp--kathara"]
    spec = build_benchmark_isp_experiment(profile)
    env = load_offline_net_env(scenario)
    origin = next(
        o
        for o in env.bgp_plan.originated
        if o.prefix == env.bgp_plan.inventory["target_prefix"]
    )
    intent = next(i for i in spec.healthy.intents if i.id.startswith("rtbh.provider."))
    assert intent.destination.kind == "node"
    assert intent.destination.name == origin.device
    assert intent.destination.address == origin.ping_address
    assert intent.traffic.round_trip


@pytest.mark.e2e
@pytest.mark.parametrize(
    "profile_key",
    [key for key, profile in BENCHMARK_PROFILES.items() if profile["supported"]],
)
def test_benchmark_isp_configuration_execution_and_recovery(
    profile_key, tmp_path, netcomplete_image, batfish_verifier
):
    spec = build_benchmark_isp_experiment(BENCHMARK_PROFILES[profile_key])
    summary = _validate_routing(spec, tmp_path, netcomplete_image, batfish_verifier)
    assert summary["synthesis"]["backend"] == "netcomplete"
    assert summary["synthesis"]["parameters"][
        "isis_metrics" if spec.deployment.igp == "isis" else "ospf_costs"
    ] == sum(
        1
        for i in spec.healthy.intents
        if i.adjacency and i.adjacency.protocol == spec.deployment.igp
    )
    assert (
        summary["counterexamples"][spec.runtime_counterexamples[0].name]["status"]
        == "rejected-in-runtime"
    )


@pytest.mark.contract
@pytest.mark.parametrize("scenario", ["isp_sun", "isp_ta1"])
def test_parallel_ospf_paths_bind_every_physical_next_hop(scenario, tmp_path):

    deployment = {
        "scenario": scenario,
        "igp": "ospf",
        "bgp_mode": "none",
        "rpki": False,
        "backend": "kathara",
        "device_profile": "frr",
    }
    env = load_offline_net_env(**deployment)
    pairs = {}
    for edge in env.plan.links:
        pairs.setdefault(frozenset((edge.endpoint_a, edge.endpoint_b)), []).append(edge)
    link = next(edges[0] for edges in pairs.values() if len(edges) > 1)
    # Losing one physical adjacency leaves the parallel router path usable.
    case = {
        **deployment,
        "failure": "link_down",
        "inject": {"host_name": link.endpoint_a, "intf_name": link.iface_a},
    }
    manifest = tmp_path / "cases.yaml"
    manifest.write_text(yaml.safe_dump({"cases": [case]}))
    (profile,) = benchmark_isp_profiles([manifest]).values()
    spec = build_benchmark_isp_experiment(profile)
    resolved = resolve_routing_requirements(spec, env)
    changed_intents = resolved.incidents[0].requirements.intents
    for endpoint in (link.endpoint_a, link.endpoint_b):
        lost = link.address_b if endpoint == link.endpoint_a else link.address_a
        routes = [
            i.route_next_hops
            for i in resolved.healthy.intents
            if i.route_next_hops
            and i.route_next_hops.node == endpoint
            and lost in i.route_next_hops.next_hops
        ]
        assert routes
        for route in routes:
            changed = next(
                i.route_next_hops
                for i in changed_intents
                if i.route_next_hops
                and (i.route_next_hops.node, i.route_next_hops.prefix)
                == (route.node, route.prefix)
            )
            assert set(changed.next_hops) == set(route.next_hops) - {lost}


def _complete_metrics(spec, original):
    """Complete only active IGP links. The physical and BGP plans stay fixed."""
    name, value = (
        ("isis_metrics", "metric") if original.igp == "isis" else ("ospf_costs", "cost")
    )
    links = active_igp_links(original.plan)
    metrics = [
        {"node": node, "interface": interface, value: 1}
        for edge in links
        for node, interface in (
            (edge.endpoint_a, edge.iface_a),
            (edge.endpoint_b, edge.iface_b),
        )
    ]
    completed = get_net_env_instance(
        spec.scenario,
        **spec.deployment.model_dump(exclude_none=True),
        routing_parameters={name: metrics},
    )
    assert completed.bgp_plan == original.bgp_plan

    def endpoints(plan):
        return {
            (e.link_id, e.endpoint_a, e.endpoint_b, e.address_a, e.address_b)
            for e in plan.links
        }

    assert endpoints(completed.plan) == endpoints(original.plan)
    assert all(e.metric == 1 for e in active_igp_links(completed.plan))
    expected = {e.link_id: 1 if e in links else e.metric for e in original.plan.links}
    assert {e.link_id: e.metric for e in completed.plan.links} == expected
    return completed


@pytest.mark.contract
@pytest.mark.parametrize("scenario", ["isp_abilene", "isp_geant"])
def test_benchmark_bgp_preserves_as_boundaries_and_fault_targets(scenario):
    spec = benchmark_design(f"{scenario}--ospf--ebgp--kathara")
    env = load_offline_net_env(
        scenario, **spec.deployment.model_dump(exclude_none=True)
    )
    original = env.plan
    asn_of = {node.device_name: node.asn for node in env.bgp_plan.nodes}
    assert any(
        i.adjacency and i.adjacency.route_reflector_client for i in spec.healthy.intents
    )
    assert len([i for i in spec.healthy.intents if i.id.startswith("business.")]) == 6
    assert spec.failure_checks[0].failure == "bgp_max_prefix_exceeded"
    # The two session ends fail; other failures follow from losing that session.
    failed = spec.failure_checks[0].expected_failed_ids
    assert len([i for i in failed if i.startswith("adj.bgp.")]) == 2
    assert all(i.startswith(("adj.bgp.", "exit.", "customer.")) for i in failed)
    assert spec.counterexamples[0].name == "missing-business-announcement"
    active = active_igp_links(original)
    assert all(asn_of[link.endpoint_a] == asn_of[link.endpoint_b] for link in active)
    _complete_metrics(spec, env)
    resolved = resolve_routing_requirements(spec, env)
    assert len(resolved.behavior) > 1


@pytest.mark.contract
@pytest.mark.parametrize("scenario", ["isp_abilene", "isp_dfn-bwin", "isp_ta2"])
def test_single_level_isis_completion_preserves_original_sketch(scenario):
    key = f"{scenario}--isis--none--kathara"
    profile = BENCHMARK_PROFILES[key]
    spec = benchmark_design(key)
    options = spec.deployment.model_dump(exclude_none=True)
    original = get_net_env_instance(scenario, **options)
    completed = _complete_metrics(spec, original)
    assert completed.igp == original.igp == "isis"
    assert original.bgp_plan is None
    assert all(
        "router isis CORE" in c and "router ospf" not in c
        for c in completed.deployment_configs.values()
    )
    resolved = resolve_routing_requirements(spec, original)
    assert spec.completion.kind == "isis_level"
    assert all(
        i.adjacency.protocol == "isis" and i.adjacency.local_interface
        for i in spec.healthy.intents
        if i.adjacency
    )
    assert any(i.route_next_hops for i in resolved.healthy.intents)
    if any(c["failure"] == "link_down" for c in profile["benchmark_cases"]):
        params = next(
            c["inject"]
            for c in profile["benchmark_cases"]
            if c["failure"] == "link_down"
        )
        assert spec.incidents[0].host_name == params["host_name"]
        assert spec.incidents[0].intf_name == params["intf_name"]
