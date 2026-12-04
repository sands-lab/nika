"""Check the RQ1 v2 measurement and admission contracts without deploying labs."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from experiment.llm_config_comparison.clos_native import observe_srl, routeros_multipath
from experiment.llm_config_comparison.file_provider import (
    CandidateFilesError,
    collect_configs,
)
from experiment.llm_config_comparison.metrics import (
    feedback,
    predicate_deltas,
    trajectory,
)
from experiment.llm_config_comparison.run import write_json
from experiment.llm_config_comparison.specs import WP2_PILOT, environment
from experiment.llm_config_comparison.v2 import (
    LabScheduler,
    live_worker,
    passing_baseline,
)
from experiment.llm_config_comparison.v2_specs import (
    block_a,
    block_b,
    block_c,
    model_prompt,
)
from experiment.llm_config_comparison.validator import break_egress_ties
from nika.net_env.synthesis.parameters import RoutingParameters
from nika.net_env.srl_validation import igp_adjacency_up

pytestmark = pytest.mark.unit


def test_two_tier_routeros_enables_multipath_in_the_rendered_instance():
    instance = "/routing bgp instance add name=main as=65001 router-id=172.16.0.1"
    connection = "/routing bgp connection add name=peer instance=main"
    assert routeros_multipath(f"{instance}\n{connection}\n", 2) == (
        f"{instance} multipath=2\n{connection}\n"
    )


def test_srl_clos_keeps_packet_and_routing_evidence(monkeypatch):
    from experiment.llm_config_comparison.published_clos.spec import (
        build_routing_clos_experiment,
    )
    from nika.net_env.contract import ValidationReport, ValidationResult

    reference = build_routing_clos_experiment("s").healthy
    bgp = next(intent for intent in reference.intents if intent.adjacency)
    ping = next(
        intent for intent in reference.intents if intent.property == "reachability"
    )
    contract = reference.model_copy(update={"intents": (bgp, ping)})

    def report(name, required):
        def observe(runtime, *, contract, plan):
            assert contract.intents == (required,)
            return ValidationReport.from_results(
                contract,
                name,
                (
                    ValidationResult(
                        intent=required.id,
                        verifier=name,
                        status="passed",
                        duration_ms=1,
                    ),
                ),
            )

        return observe

    module = "experiment.llm_config_comparison.clos_native"
    monkeypatch.setattr(f"{module}.verify_isp_contract", report("packet", ping))
    monkeypatch.setattr(f"{module}.verify_srl_contract", report("routing", bgp))

    result = observe_srl(None, contract=contract)
    assert result.status == "passed"
    assert [row.intent for row in result.results] == [bgp.id, ping.id]
    assert [row.evidence["platform_verifier"] for row in result.results] == [
        "routing",
        "packet",
    ]


def test_matrix_sizes_and_campus_link_bindings():
    if not WP2_PILOT.is_file():
        pytest.skip("WP2 pilot manifest is a host experiment input")
    a = dict(block_a(WP2_PILOT))
    b = dict(block_b(a))
    c = dict(block_c())
    assert (len(a), len(b), len(c)) == (12, 8, 6)
    assert len(a | b | c) == 26
    assert {key: len(environment(spec).lab.machines) for key, spec in b.items()} == {
        "clos-m-frr": 44,
        "clos-l-frr": 88,
        "campus-m-frr": 42,
        "campus-l-frr": 182,
        "enterprise-m-frr": 46,
        "enterprise-l-frr": 134,
        "isp-m-frr": 45,
        "isp-l-frr": 101,
    }
    for key, spec in (a | b).items():
        if key.startswith("campus-"):
            prompt = model_prompt(spec, environment(spec))
            assert (
                len(prompt["fixed_ospf_links"])
                == len(
                    tuple(intent for intent in spec.healthy.intents if intent.adjacency)
                )
                // 2
            )
            assert {link["area"] for link in prompt["fixed_ospf_links"]} == {
                "0",
                "1",
            }
        if key.startswith("campus-") and key in b:
            outage = next(
                item for item in spec.incidents if item.name == "access-link-down"
            )
            flows = [intent for intent in outage.requirements.intents if intent.source]
            assert all(
                (flow.expected == "unreachable")
                == (outage.host_name in {flow.source.name, flow.destination.name})
                for flow in flows
            )
        if key.startswith("enterprise-") and key in b:
            prompt = model_prompt(spec, environment(spec))
            outage = next(
                state
                for state in prompt["operating_states"]
                if state["name"] == "primary-underlay-down"
            )
            tunnels = prompt["fixed_overlay"]["hq_edge"]["tunnels"]
            primary = next(
                tunnel["wan_interface"]
                for tunnel in tunnels
                if tunnel["interface"] == "wg_br1"
            )
            assert ["hq_edge", primary] in outage["down_link"]


def test_file_collection_carries_forward_only_ordinary_files(tmp_path):
    (tmp_path / "valid.conf").write_text("valid")
    (tmp_path / "alias.conf").symlink_to(Path("/etc/passwd"))
    with pytest.raises(
        CandidateFilesError, match=r"invalid=\['alias.conf'\]"
    ) as failure:
        collect_configs(tmp_path, {"valid.conf", "alias.conf", "missing.conf"})
    assert failure.value.configs == {"valid": "valid"}


def test_round_trajectory_measures_repairs_and_regressions(tmp_path):
    from experiment.llm_config_comparison.clos import clos_experiment

    spec = clos_experiment("frr")
    first, second = (intent.id for intent in spec.healthy.intents[:2])
    previous = {
        "predicate_statuses": {
            f"healthy/{first}": "failed",
            f"healthy/{second}": "passed",
        }
    }
    write_json(
        tmp_path / "runtime-healthy.json",
        {
            "results": [
                {"intent": first, "status": "passed"},
                {
                    "intent": second,
                    "status": "failed",
                    "evidence": {"neighbor_state": "Idle"},
                },
            ]
        },
    )
    result = {"L1": "passed", "L2": "passed", "L3": "failed", "batfish": "unsupported"}
    measured = trajectory(
        tmp_path, result, spec, {"leaf": "second\n"}, 5, previous, {"leaf": "first\n"}
    )
    assert measured["predicates_fixed"] == [f"healthy/{first}"]
    assert measured["predicates_regressed"] == [f"healthy/{second}"]
    assert measured["changed_devices"] == ["leaf"]
    assert measured["diff_lines_added"] == measured["diff_lines_removed"] == 1
    assert measured["batfish_pct"] == "unsupported"
    delivered = json.loads(json.dumps(feedback(tmp_path, result, spec)))
    assert delivered["intent_failures"][0]["expected"]["id"] == second
    assert (
        delivered["intent_failures"][0]["observed"]["evidence"]["neighbor_state"]
        == "Idle"
    )
    assert not passing_baseline(result)
    assert passing_baseline(result | {"L3": "passed"})


def test_predicate_deltas_include_a_first_pass_after_unrun_state():
    current = {"now-measured": "passed", "regressed": "failed", "not-run": "not_run"}
    previous = {"now-measured": "not_run", "regressed": "passed", "not-run": "passed"}
    assert predicate_deltas(current, previous) == {
        "predicates_fixed": ["now-measured"],
        "predicates_regressed": ["regressed"],
    }
    assert predicate_deltas(current, None) == {
        "predicates_fixed": [],
        "predicates_regressed": [],
    }


@pytest.mark.parametrize(
    ("available", "slot", "allowed"),
    [
        (19, "small-frr", False),
        (20, "small-frr", True),
        (23, "native-medium", False),
        (24, "large", True),
    ],
)
def test_scheduler_floors(monkeypatch, available, slot, allowed):
    monkeypatch.setattr(
        "experiment.llm_config_comparison.v2.available_gib", lambda: available
    )
    scheduler = LabScheduler(None)
    assert scheduler.eligible(slot) is allowed


def test_scheduler_reservation_and_limits(monkeypatch):
    monkeypatch.setattr("experiment.llm_config_comparison.v2.available_gib", lambda: 50)
    scheduler = LabScheduler(None)
    scheduler.active["small-frr"] = 4
    assert not scheduler.eligible("small-frr")
    assert not scheduler.eligible("large")
    scheduler.active["native-medium"] = 2
    assert not scheduler.eligible("native-medium")


def test_admission_reserves_cold_startup_and_tracks_committed_memory(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("experiment.llm_config_comparison.v2.available_gib", lambda: 50)
    scheduler = LabScheduler(None)
    scheduler.active["native-medium"] = 1
    scheduler.admitted[tmp_path] = 22
    assert not scheduler.eligible("native-medium", reserve=22)
    assert scheduler.eligible("small-frr", reserve=2)
    monkeypatch.setattr("experiment.llm_config_comparison.v2.available_gib", lambda: 29)
    assert not scheduler.eligible("native-medium", reserve=7)
    (tmp_path / "startup.json").touch()
    assert scheduler.eligible("native-medium", reserve=7)
    assert not scheduler.eligible("native-medium", reserve=22)


def test_native_verifier_binds_the_fixed_design_before_install(tmp_path, monkeypatch):
    target = "experiment.llm_config_comparison.v2"
    env = SimpleNamespace(deployment_configs={"router": "fixed"})
    monkeypatch.setattr(f"{target}.environment", lambda _: env)
    monkeypatch.setattr(f"{target}.resolve_routing_requirements", lambda spec, _: spec)
    monkeypatch.setattr(
        f"{target}.validator.runtime_observer",
        lambda spec, environment: environment.deployment_configs["router"],
    )

    def install(environment, configs):
        environment.deployment_configs = configs

    def checks(spec, environment, output, result, observer, **kwargs):
        assert observer == "fixed"
        assert environment.deployment_configs == {"router": "candidate"}

    monkeypatch.setattr(f"{target}.validator.install", install)
    monkeypatch.setattr(f"{target}.validator.runtime_checks", checks)
    live_worker("spec", {"router": "candidate"}, tmp_path, 24)


def test_distinct_egresses_preserve_the_solver_as_preference():
    original = RoutingParameters.model_validate(
        {
            "bgp_imports": [
                {
                    "node": node,
                    "neighbor": "192.0.2.2",
                    "terms": [
                        {
                            "prefix": "198.51.100.0/24",
                            "permit": True,
                            "local_preference": preference,
                        }
                    ],
                }
                for node, preference in (
                    ("border_a", 2),
                    ("border_b", 2),
                    ("border_c", 1),
                )
            ]
        }
    )
    result = break_egress_ties(original)
    values = [item.terms[0].local_preference for item in result.bgp_imports]
    assert len(set(values)) == 3
    assert values[2] < min(values[:2])


def test_srl_ospf_uses_wire_identity_with_an_arbitrary_instance_name():
    adjacency = SimpleNamespace(
        protocol="ospf",
        local_router_id="192.0.2.1",
        ospf_area="0.0.0.1",
        remote_address="198.51.100.2",
        remote_router_id="192.0.2.2",
    )
    state = {
        "instance": [
            {
                "name": "main",
                "router-id": adjacency.local_router_id,
                "area": [
                    {
                        "area-id": adjacency.ospf_area,
                        "interface": [
                            {
                                "interface-name": "ethernet-1/2.0",
                                "neighbor": [
                                    {
                                        "adjacency-state": "full",
                                        "address": adjacency.remote_address,
                                        "router-id": adjacency.remote_router_id,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    assert igp_adjacency_up(state, "ethernet-1/2.0", adjacency)
    assert not igp_adjacency_up(state, "ethernet-1/3.0", adjacency)
    adjacency.ospf_area = "0.0.0.0"
    assert not igp_adjacency_up(state, "ethernet-1/2.0", adjacency)
