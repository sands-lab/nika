from __future__ import annotations

import pytest

from nika.net_env.contract import (
    AdjacencyExpectation,
    NetworkEntity,
    TrafficSelector,
    ValidationContract,
    ValidationIntent,
    ValidationSanityResult,
)
from nika.validation.base import ValidationSnapshot
from nika.validation.batfish.verifier import BatfishVerifier

pytestmark = pytest.mark.unit


class _FakeClient:
    def __init__(self, answers=None, sanity=()):
        self.answers = answers or {}
        self.sanity = sanity
        self.closed = False

    def initialize(self, snapshot):
        return {"snapshot": snapshot.snapshot_id, "components": {"Batfish": "test"}}

    def execute(self, question):
        return self.answers.get(question.kind, [])

    def sanity_checks(self):
        return self.sanity

    def close(self):
        self.closed = True


class _FailedClient(_FakeClient):
    def initialize(self, snapshot):
        raise ConnectionError("Batfish unavailable")


def _snapshot(tmp_path) -> ValidationSnapshot:
    return ValidationSnapshot(snapshot_id="snapshot", path=tmp_path, metadata={})


def _contract(*intents: ValidationIntent) -> ValidationContract:
    return ValidationContract(
        contract_id="test.batfish",
        scenario="test",
        design_source={"source": "unit design"},
        intents=tuple(sorted(intents, key=lambda item: item.id)),
    )


def _flow(property_name: str) -> ValidationIntent:
    return ValidationIntent(
        id=f"flow.{property_name}",
        description="Flow expectation.",
        property=property_name,
        expected={"reachability": "reachable", "isolation": "unreachable"}[
            property_name
        ],
        source=NetworkEntity(kind="endpoint", name="client", address="10.0.0.2"),
        destination=NetworkEntity(kind="endpoint", name="server", address="10.0.1.2"),
        traffic=TrafficSelector(protocol="icmp"),
    )


def test_flow_mutations_return_concrete_counterexamples(tmp_path) -> None:
    violation = {"Flow": "icmp 10.0.0.2 -> 10.0.1.2", "Traces": "LOOP"}
    report = BatfishVerifier(
        client=_FakeClient(answers={"reachability": [violation]})
    ).verify(_contract(_flow("isolation")), _snapshot(tmp_path))
    result = report.results[0]
    assert result.status == "failed"
    assert result.evidence["violations"][0]["rows"] == [violation]
    assert report.coverage is not None
    assert report.coverage.failed == 1


def test_bgp_remote_as_mismatch_is_reported_as_failed_session(tmp_path) -> None:
    intent = ValidationIntent(
        id="adj.bgp.r1.r2",
        description="Expected BGP peer.",
        property="adjacency",
        expected="established",
        adjacency=AdjacencyExpectation(
            protocol="bgp",
            local_node="r1",
            remote_node="r2",
            local_address="10.0.0.1",
            remote_address="10.0.0.2",
            local_asn=65001,
            remote_asn=65002,
            session_type="ebgp",
        ),
    )
    incompatible = {
        "analysis": "compatibility",
        "Node": "r1",
        "Remote_Node": "r2",
        "Local_IP": "10.0.0.1",
        "Remote_IP": "10.0.0.2",
        "Local_AS": 65001,
        "Remote_AS": 65100,
        "Configured_Status": "HALF_OPEN",
    }
    report = BatfishVerifier(
        client=_FakeClient(answers={"bgp_adjacency": [incompatible]})
    ).verify(_contract(intent), _snapshot(tmp_path))
    assert report.results[0].status == "failed"
    assert report.results[0].evidence["violations"] == [incompatible]
    assert report.coverage is not None
    assert report.coverage.by_adjacency_protocol["bgp"].failed == 1


def test_ospf_area_mismatch_is_reported_with_session_evidence(tmp_path) -> None:
    intent = ValidationIntent(
        id="adj.ospf.r1.r2",
        description="Expected OSPF peer.",
        property="adjacency",
        expected="established",
        adjacency=AdjacencyExpectation(
            protocol="ospf",
            local_node="r1",
            remote_node="r2",
            local_address="10.0.0.1",
            remote_address="10.0.0.2",
            local_router_id="1.1.1.1",
            remote_router_id="2.2.2.2",
            ospf_area="0.0.0.0",
        ),
    )
    mismatch = {
        "Interface": "r1[eth0]",
        "Remote_Interface": "r2[eth0]",
        "IP": "10.0.0.1",
        "Remote_IP": "10.0.0.2",
        "Area": 0,
        "Remote_Area": 1,
        "Session_Status": "AREA_MISMATCH",
    }
    report = BatfishVerifier(
        client=_FakeClient(answers={"ospf_adjacency": [mismatch]})
    ).verify(_contract(intent), _snapshot(tmp_path))
    assert report.results[0].status == "failed"
    assert report.results[0].evidence["violations"] == [mismatch]
    assert report.coverage is not None
    assert report.coverage.by_adjacency_protocol["ospf"].failed == 1


def test_unsupported_intent_and_sanity_error_are_counted_separately(tmp_path) -> None:
    unsupported = _flow("reachability").model_copy(
        update={
            "source": NetworkEntity(
                kind="prefix", name="source-prefix", address="10.0.0.0/24"
            )
        }
    )
    sanity = (
        ValidationSanityResult(
            check="forwarding_loops", status="failed", duration_ms=1
        ),
    )
    report = BatfishVerifier(client=_FakeClient(sanity=sanity)).verify(
        _contract(unsupported), _snapshot(tmp_path)
    )
    assert report.results[0].status == "unsupported"
    assert report.results[0].supported is False
    assert report.coverage is not None
    assert report.coverage.unsupported == 1
    assert report.status == "failed"


def test_provider_initialization_error_returns_a_complete_report(tmp_path) -> None:
    contract = _contract(_flow("reachability"), _flow("isolation"))
    client = _FailedClient()
    report = BatfishVerifier(client=client).verify(contract, _snapshot(tmp_path))
    assert report.status == "error"
    assert all(result.status == "error" for result in report.results)
    assert report.sanity[0].check == "provider_initialization"
    # The analyzer network is deleted even when initialization fails.
    assert client.closed


def test_rpki_flow_is_explicitly_unsupported_but_adjacency_is_modeled(
    tmp_path,
) -> None:
    flow = _flow("reachability")
    adjacency = ValidationIntent(
        id="adj.bgp.r1.r2",
        description="Expected BGP peer.",
        property="adjacency",
        expected="established",
        adjacency=AdjacencyExpectation(
            protocol="bgp",
            local_node="r1",
            remote_node="r2",
            local_address="10.0.0.1",
            remote_address="10.0.0.2",
            local_asn=65001,
            remote_asn=65002,
            session_type="ebgp",
        ),
    )
    contract = ValidationContract(
        contract_id="test.rpki",
        scenario="test",
        design_source={"bgp_mode": "ebgp", "rpki": True},
        intents=tuple(sorted((flow, adjacency), key=lambda item: item.id)),
    )
    established = {
        "analysis": "establishment",
        "Node": "r1",
        "Remote_Node": "r2",
        "Local_IP": "10.0.0.1",
        "Remote_IP": "10.0.0.2",
        "Established_Status": "ESTABLISHED",
    }
    compatible = {
        "analysis": "compatibility",
        "Node": "r1",
        "Remote_Node": "r2",
        "Local_IP": "10.0.0.1",
        "Remote_IP": "10.0.0.2",
        "Configured_Status": "UNIQUE_MATCH",
        "Local_AS": 65001,
        "Remote_AS": 65002,
        "Session_Type": "EBGP_SINGLEHOP",
    }
    report = BatfishVerifier(
        client=_FakeClient(answers={"bgp_adjacency": [compatible, established]})
    ).verify(contract, _snapshot(tmp_path))
    by_id = {result.intent: result for result in report.results}
    assert by_id[flow.id].status == "unsupported"
    assert "RPKI" in (by_id[flow.id].reason or "")
    assert by_id[adjacency.id].status == "passed"


@pytest.mark.parametrize("property_name", ["bgp_route", "route_policy"])
def test_missing_routing_observations_cannot_satisfy_requirements(
    tmp_path, property_name
) -> None:
    from nika.net_env.contract import BgpRouteExpectation, RoutePolicyExpectation

    expectation = (
        dict(
            bgp_route=BgpRouteExpectation(
                node="r1", prefix="198.51.100.0/24", exit_asn=65101
            )
        )
        if property_name == "bgp_route"
        else dict(
            route_policy=RoutePolicyExpectation(
                node="r1",
                peer="upstream",
                remote_address="10.0.0.1",
                prefix="198.51.100.0/24",
                permit=False,
            )
        )
    )
    intent = ValidationIntent(
        id="routing.required",
        description="An absent answer is not evidence for the required routing behavior.",
        property=property_name,
        expected="selected" if property_name == "bgp_route" else "policy_compliant",
        **expectation,
    )
    report = BatfishVerifier(client=_FakeClient()).verify(
        _contract(intent), _snapshot(tmp_path)
    )
    assert report.status == "failed"
    assert report.results[0].status == "failed"


@pytest.mark.parametrize(
    "vrf,addresses,expected_status",
    [
        ("default", [], "failed"),
        ("default", ["10.0.0.1"], "failed"),
        ("other", ["10.0.0.1", "10.0.0.2"], "failed"),
        ("default", ["10.0.0.1", "10.0.0.2"], "passed"),
    ],
)
def test_route_next_hops_requires_exact_nonempty_set_in_declared_vrf(
    tmp_path, vrf, addresses, expected_status
):
    from nika.net_env.contract import RouteNextHopsExpectation

    intent = ValidationIntent(
        id="route.ecmp",
        description="Both declared next hops are required.",
        property="route_next_hops",
        expected="next_hops_match",
        route_next_hops=RouteNextHopsExpectation(
            node="r1", prefix="192.0.2.0/24", next_hops=("10.0.0.1", "10.0.0.2")
        ),
    )
    rows = [
        {"Node": "r1", "VRF": vrf, "Network": "192.0.2.0/24", "Next_Hop_IP": address}
        for address in addresses
    ]
    report = BatfishVerifier(
        client=_FakeClient(answers={"route_next_hops": rows})
    ).verify(_contract(intent), _snapshot(tmp_path))
    assert report.results[0].status == expected_status


@pytest.mark.parametrize(
    "active,shadowed,expected_status",
    [(False, False, "failed"), (True, False, "passed"), (True, True, "failed")],
)
def test_runtime_ecmp_counts_selected_installed_active_next_hops(
    active, shadowed, expected_status
):
    import json

    from nika.net_env.contract import RouteNextHopsExpectation
    from nika.net_env.frr_validation import intent_command, verify_frr_contract
    from nika.probes.collection import CommandResult, VerifyCollection

    intent = ValidationIntent(
        id="route.ecmp",
        description="Usable installed paths are required.",
        property="route_next_hops",
        expected="next_hops_match",
        route_next_hops=RouteNextHopsExpectation(
            node="r1", prefix="192.0.2.0/24", next_hops=("10.0.0.1", "10.0.0.2")
        ),
    )
    request = intent_command(intent)
    payload = {
        "192.0.2.0/24": [
            {
                "selected": True,
                "destSelected": True,
                "installed": True,
                "nexthops": [
                    {"ip": "10.0.0.1", "fib": True, "active": active},
                    {"ip": "10.0.0.2", "fib": True, "active": True},
                ],
            }
        ]
    }
    if shadowed:
        # Observed on FRR: an unselected OSPF route can retain active FIB
        # next-hop flags while the selected route discards this prefix.
        for field in ("selected", "destSelected", "installed"):
            payload["192.0.2.0/24"][0].pop(field)
        payload["192.0.2.0/24"].insert(
            0,
            {
                "selected": True,
                "destSelected": True,
                "installed": True,
                "nexthops": [{"fib": True, "active": True, "blackhole": True}],
            },
        )
    observations = VerifyCollection(
        {(request.node, request.command): CommandResult(json.dumps(payload), 0)},
        ["r1"],
        0,
    )
    report = verify_frr_contract(observations, contract=_contract(intent), plan=None)
    assert report.results[0].status == expected_status


def test_flow_prefetch_only_reuses_empty_unions_with_identical_constraints():
    from nika.validation.batfish.client import BatfishClient
    from nika.validation.batfish.compiler import BatfishQuestion

    client = object.__new__(BatfishClient)
    client._empty_flows = set()
    queried = []

    def execute(question):
        queried.append(question.parameters)
        return (
            [] if question.parameters["actions"] == "failure" else [{"Flow": "witness"}]
        )

    client.execute = execute
    questions = [
        BatfishQuestion(
            kind="reachability",
            parameters={"actions": action, "headers": {"dstIps": address}},
            purpose="test",
        )
        for address in ("192.0.2.1", "192.0.2.2")
        for action in ("success", "failure")
    ]
    client.prefetch_flow_queries(questions)
    assert len(queried) == 2
    assert all(q["headers"]["dstIps"] == "192.0.2.1,192.0.2.2" for q in queried)
    assert len(client._empty_flows) == 2
    assert all('"actions": "failure"' in params for _, params in client._empty_flows)


def test_batfish_client_scopes_network_per_snapshot_path(tmp_path):
    from nika.validation.batfish.client import BatfishClient

    class _FakeSession:
        def __init__(self):
            self.networks = []

        def set_network(self, name):
            self.networks.append(name)

        def init_snapshot(self, path, *, name, overwrite):
            return name

        def get_component_versions(self):
            return {"Batfish": "test"}

    client = object.__new__(BatfishClient)
    client._session = _FakeSession()
    client._empty_flows = set()
    client._question_cache = {}
    client._snapshot_metadata = {}

    first = tmp_path / "shard-0"
    second = tmp_path / "shard-1"
    first.mkdir()
    second.mkdir()
    r1 = client.initialize(
        ValidationSnapshot(snapshot_id="config-sanity", path=first, metadata={})
    )
    r2 = client.initialize(
        ValidationSnapshot(snapshot_id="config-sanity", path=second, metadata={})
    )
    assert r1["network"] != r2["network"]
    assert r1["network"].startswith("nika_config-sanity_")
    assert r2["network"].startswith("nika_config-sanity_")
