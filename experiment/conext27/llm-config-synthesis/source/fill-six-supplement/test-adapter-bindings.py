"""Offline checks for the independently staged native role adapters."""

from copy import deepcopy
from pathlib import Path

import pytest

from experiment.llm_config_comparison.fill_six import VARIANTS
from experiment.llm_config_comparison.mixed_enterprise import srl_ospf_neighbor
from experiment.llm_config_comparison.specs import configuration_paths, environment
from experiment.llm_config_comparison.v2_specs import model_prompt
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.workflows.validation.scenario_spec import ScenarioExperiment

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("key", sorted(VARIANTS))
def test_contract_and_topology_equal_to_reference(key):
    entry = VARIANTS[key]
    original = ScenarioExperiment.model_validate_json(
        (ROOT / "full" / entry.donor / "spec.json").read_text()
    )
    candidate = ScenarioExperiment.model_validate_json(
        (ROOT / "fill-six-supplement" / key / "spec.json").read_text()
    )
    donor, env = environment(original), environment(candidate)
    assert donor._topology_segments() == env._topology_segments()
    assert len(donor.lab.machines) == len(env.lab.machines)
    assert donor.router_roles() == env.router_roles()
    published = resolve_routing_requirements(original, donor)
    bound = resolve_routing_requirements(candidate, env)
    assert published.model_dump(exclude={"deployment"}) == bound.model_dump(
        exclude={"deployment"}
    )
    prompt = model_prompt(candidate, env)
    assert set(configuration_paths(env)) == {
        name for name, node in prompt["nodes"].items() if "output_file" in node
    }
    assert {
        node
        for node, row in prompt["nodes"].items()
        if row["platform"] == entry.platform
    } == set(env.providers)


def test_srl_ospf_checks_observed_neighbor_address_router_id_area_and_port():
    state = {
        "network-instance": [
            {
                "protocols": {
                    "ospf": {
                        "instance": [
                            {
                                "area": [
                                    {
                                        "area-id": "0.0.0.1",
                                        "interface": [
                                            {
                                                "interface-name": "ethernet-1/3.0",
                                                "neighbor": [
                                                    {
                                                        "router-id": "172.16.0.7",
                                                        "address": "172.16.0.7",
                                                        "adjacency-state": "srl_nokia-ospf:full",
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                },
            }
        ],
    }
    expected = ("0.0.0.1", "ethernet-1/3.0", "172.16.0.7", "172.16.0.7")
    assert srl_ospf_neighbor(state, *expected)
    for key, wrong in enumerate(
        ("0.0.0.0", "ethernet-1/2.0", "172.16.0.9", "172.16.0.9")
    ):
        binding = list(expected)
        binding[key] = wrong
        assert not srl_ospf_neighbor(state, *binding)
    changed = deepcopy(state)
    changed["network-instance"][0]["protocols"]["ospf"]["instance"][0]["area"][0][
        "interface"
    ][0]["neighbor"][0]["adjacency-state"] = "init"
    assert not srl_ospf_neighbor(changed, *expected)
