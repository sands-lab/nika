from __future__ import annotations

import pytest

from nika.evaluator.scoring import score_rca
from nika.problems.rca.materialize import (
    build_ground_truth,
    build_multi_ground_truth,
    ground_truth_for_case,
)
from nika.problems.registry import (
    get_problem_class,
    list_avail_problem_instances,
    list_avail_problem_names,
)
from nika.problems.base import FailureDomain
from nika.problems.rca import (
    FaultResource,
    RootCause,
    UnresolvedRootCauseError,
    canonical_root_causes,
    healthy_ground_truth,
    interface_resource,
    link_resource,
    node_resource,
    resource_from_id,
)
from nika.problems.rca.inventory import (
    canonical_link_name,
    catalog_resources,
    kernel_data_interface,
    link_containing_endpoint,
    load_offline_net_env,
    resolve_default_intf,
    select_host_interface,
)


class _Spec:
    def __init__(self, endpoints: tuple[str, ...]):
        self.links = [type("Link", (), {"endpoints": endpoints})()]


class _Env:
    def __init__(self, endpoints: tuple[str, ...], backend: str = "kathara"):
        self.backend = backend
        self.lab = None
        self._spec = _Spec(endpoints)

    def get_lab_spec(self):
        return self._spec


def _resources(problem: str, params: dict, env: _Env, *, release=None):
    return (
        ground_truth_for_case(
            problem=problem,
            params=params,
            scenario="simple_bgp",
            net_env=env,
            release=release,
        )
        .root_causes[0]
        .resource
    )


@pytest.mark.contract
class ResourceMappingTest:
    def test_every_failure_declares_failure_domain(self) -> None:
        problems = list_avail_problem_instances()
        assert problems
        assigned: set[str] = set()
        for name, cls in problems.items():
            assert cls.META is not None, name
            assert set(cls.taxonomy_metadata()) == {"failure_domain"}
            assert cls.__module__.split(".")[-2] == cls.META.failure_domain, name
            assert cls.META.failure_domain in FailureDomain, name
            assigned.add(name)

        assert assigned == set(list_avail_problem_names())

    def test_every_failure_implements_mapping(self) -> None:
        missing = [
            name
            for name, cls in list_avail_problem_instances().items()
            if "root_cause_resources" not in cls.__dict__
        ]
        assert missing == [], missing
        assert set(list_avail_problem_names())

    def test_link_packet_corruption_replaces_legacy_names(self) -> None:
        assert "link_packet_corruption" in list_avail_problem_names()
        assert "link_high_packet_corruption" not in list_avail_problem_names()
        assert "physical_link_corruption" not in list_avail_problem_names()
        assert get_problem_class("link_high_packet_corruption") is get_problem_class(
            "link_packet_corruption"
        )
        assert get_problem_class("physical_link_corruption") is get_problem_class(
            "link_packet_corruption"
        )

    def test_silent_egress_packet_loss_replaces_legacy_name(self) -> None:
        assert "silent_egress_packet_loss" in list_avail_problem_names()
        assert "faulty_egress_interface" not in list_avail_problem_names()
        assert get_problem_class("faulty_egress_interface") is get_problem_class(
            "silent_egress_packet_loss"
        )

    def test_link_down_is_undirected_link(self) -> None:
        env = _Env(("pc1:eth0", "router1:eth0"))
        resource = _resources(
            "link_down", {"host_name": "pc1", "intf_name": "eth0"}, env
        )
        assert resource.kind == "link"
        assert resource.id == "link/pc1:eth0--router1:eth0"

    def test_link_quality_is_link_even_on_lan(self) -> None:
        env = _Env(
            ("pc1:eth0", "pc2:eth0", "r1:eth0", "a:eth0", "b:eth0", "c:eth0", "d:eth0")
        )
        resource = _resources("link_packet_corruption", {"host_name": "pc1"}, env)
        assert resource.kind == "link"
        assert resource.id.startswith("link/")
        assert "pc1:eth0" in resource.name

    @pytest.mark.parametrize(
        "fault", ["device_flow_blackhole", "device_forwarding_packet_corruption"]
    )
    @pytest.mark.parametrize(
        ("endpoints", "routers", "switches", "params", "credited", "victim"),
        [
            (
                ("spine:eth1", "leaf:eth0"),
                ["spine", "leaf"],
                [],
                {"forwarding_device": "spine", "intf_name": "eth1"},
                {"node/spine", "node/leaf"},
                "node/web",
            ),
            (
                ("access_sw:eth3", "router_core:eth1"),
                ["router_core"],
                ["access_sw"],
                {"forwarding_device": "access_sw", "intf_name": "eth3"},
                {"node/access_sw", "node/router_core"},
                "node/client2",
            ),
            (
                ("leaf_2:eth1", "web_2:eth0"),
                [],
                ["leaf_2"],
                {"forwarding_device": "leaf_2", "intf_name": "eth1"},
                {"node/leaf_2"},
                "node/web_2",
            ),
        ],
    )
    def test_forwarding_fault_credits_only_forwarding_devices(
        self, fault, endpoints, routers, switches, params, credited, victim
    ):
        env = _Env(endpoints)
        env.routers, env.switches = routers, switches
        truth = ground_truth_for_case(
            problem=fault, params=params, scenario="dc_clos", net_env=env
        ).model_dump()
        assert {rc["resource_id"] for rc in truth["root_causes"]} == credited
        for resource, expected in [
            *((device, 1) for device in sorted(credited)),
            (victim, 0),
        ]:
            submission = {
                "root_causes": [{"resource_id": resource, "fault_type": fault}]
            }
            scores = score_rca(submission, truth)
            assert scores["rca_f1"] == scores["localization_accuracy"] == expected

    @pytest.mark.parametrize("release", ["0.2.0"])
    def test_published_forwarding_corruption_credits_the_target(self, release):
        env = _Env(("spine:eth1", "leaf:eth0"))
        env.routers, env.switches = ["spine", "leaf"], []
        truth = ground_truth_for_case(
            problem="device_forwarding_packet_corruption",
            params={"forwarding_device": "spine", "intf_name": "eth1"},
            scenario="dc_clos",
            net_env=env,
            release=release,
        )
        assert [rc.resource_id for rc in truth.root_causes] == ["node/spine"]
        cls = get_problem_class(
            "device_forwarding_packet_corruption", "dc_clos", release
        )
        assert cls.root_cause_resource_match == "all"

    def test_dhcp_client_is_not_a_root_cause(self) -> None:
        env = _Env(("pc1:eth0", "dhcp:eth0"))
        resource = _resources(
            "dhcp_missing_subnet",
            {"host_name": "dhcp", "host_name_2": "pc1"},
            env,
        )
        assert resource.id == "node/dhcp"

    def test_ip_conflict_marks_mutated_interface_only(self) -> None:
        env = _Env(("pc1:eth0", "pc2:eth0"))
        resource = _resources(
            "host_ip_conflict",
            {"host_name": "pc1", "host_name_2": "pc2"},
            env,
        )
        assert resource.id == "interface/pc2/eth0"

    def test_host_vpn_alias_maps_to_wireguard_interface(self) -> None:
        env = _Env(("br1_edge:eth0", "hq_edge:eth0"))
        # Legacy id resolves to wireguard_peer_key_misconfiguration.
        resource = _resources(
            "host_vpn_membership_missing",
            {"host_name": "br1_edge", "intf_name": "wg_hq"},
            env,
        )
        assert resource.id == "interface/br1_edge/wg_hq"

    def test_wireguard_peer_key_is_wg_interface(self) -> None:
        env = _Env(("br1_edge:eth0", "hq_edge:eth0"))
        resource = _resources(
            "wireguard_peer_key_misconfiguration",
            {"host_name": "br1_edge", "intf_name": "wg_hq"},
            env,
        )
        assert resource.id == "interface/br1_edge/wg_hq"

    def test_wireguard_allowed_ips_is_wg_interface(self) -> None:
        env = _Env(("br1_edge:eth0", "hq_edge:eth0"))
        resource = _resources(
            "wireguard_allowed_ips_misconfiguration",
            {
                "host_name": "br1_edge",
                "intf_name": "wg_hq",
                "target_prefix": "10.0.20.0/24",
            },
            env,
        )
        assert resource.id == "interface/br1_edge/wg_hq"

    def test_resources_follow_inject_not_side_effects(self) -> None:
        env = _Env(("br1_edge:eth0", "hq_edge:eth0"))
        from nika.problems.registry import get_problem_class

        cls = get_problem_class("host_vpn_membership_missing")
        assert cls is not None
        assert cls.root_cause_name == "wireguard_peer_key_misconfiguration"
        problem = cls.__new__(cls)
        problem.net_env = env
        problem.parse_params({"host_name": "br1_edge", "intf_name": "wg_hq"})
        resources = problem.root_cause_resources(problem._resolved_params)
        assert [r.node for r in resources] == ["br1_edge"]

    def test_networkpolicy_is_k8s(self) -> None:
        env = _Env(("n1:eth0", "n2:eth0"))
        resource = _resources(
            "k8s_networkpolicy_deny",
            {
                "namespace": "word-ns",
                "policy_name": "nika-deny-ingress",
                "pod_selector": "app=word",
                "symptom_url": "http://datacenter.com/word",
                "control_url": "http://datacenter.com/weather?location=London",
            },
            env,
        )
        assert resource.id == "k8s/NetworkPolicy/word-ns/nika-deny-ingress"

    def test_vxlan_neighbor_stale_is_source_node(self) -> None:
        env = _Env(("n1:eth0", "n2:eth0"))
        resource = _resources(
            "k8s_vxlan_neighbor_stale",
            {"control_node": "n1", "node_name": "n2", "peer_name": "n1"},
            env,
        )
        assert resource.id == "node/n2"

    def test_coredns_is_node_holding_drop_rules(self) -> None:
        env = _Env(("n1:eth0", "n2:eth0"))
        resource = _resources(
            "k8s_coredns_isolated", {"control_node": "n1", "node_name": "n1"}, env
        )
        assert resource.id == "node/n1"

    @pytest.mark.parametrize(
        ("release", "owner"), [("0.2.0", "web1"), ("0.3.0", "pc1")]
    )
    def test_web_dos_attribution_by_release(self, release, owner) -> None:
        env = _Env(("web:eth0", "atk:eth0"))
        resource = _resources(
            "web_dos_attack",
            {"host_name": "web1", "attacker_device": "pc1"},
            env,
            release=release,
        )
        assert resource.id == f"node/{owner}"

    def test_build_ground_truth_one_object(self) -> None:
        env = _Env(("pc1:eth0", "r1:eth0"))
        from nika.problems.registry import get_problem_class

        cls = get_problem_class("link_down")
        assert cls is not None
        problem = cls.__new__(cls)
        problem.net_env = env
        problem._resolved_params = None
        gt = build_ground_truth(problem, {"host_name": "pc1", "intf_name": "eth0"}, env)
        assert gt.is_anomaly
        assert len(gt.root_causes) == 1
        assert gt.root_causes[0].fault_type == "link_down"
        assert gt.root_causes[0].resource is not None
        assert gt.root_causes[0].resource.id == "link/pc1:eth0--r1:eth0"
        assert gt.failure_domain == "link_interface"

    def test_multi_root_cause(self) -> None:
        env = _Env(("pc1:eth0", "r1:eth0"))
        from nika.problems.registry import get_problem_class

        def _piece(name: str, params: dict):
            cls = get_problem_class(name)
            assert cls is not None
            inst = cls.__new__(cls)
            inst.net_env = env
            inst.parse_params(params)
            return inst

        gt = build_multi_ground_truth(
            [
                _piece("link_down", {"host_name": "pc1", "intf_name": "eth0"}),
                _piece("host_missing_ip", {"host_name": "pc1"}),
            ],
            failure_domain="multiple_faults",
        )
        assert len(gt.root_causes) == 2
        assert {item.fault_type for item in gt.root_causes} == {
            "link_down",
            "host_missing_ip",
        }

    def test_unknown_failure_unresolved(self) -> None:
        with pytest.raises(UnresolvedRootCauseError):
            ground_truth_for_case(
                problem="not_a_real_fault",
                params={},
                scenario="simple_bgp",
                net_env=_Env(("a:eth0", "b:eth0")),
            )


@pytest.mark.contract
class OfflineCaseTruthTest:
    def test_simple_bgp_link_down(self) -> None:
        gt = ground_truth_for_case(
            problem="link_down",
            params={"host_name": "pc1", "intf_name": "eth0"},
            scenario="simple_bgp",
        )
        assert gt.root_causes[0].resource.id == "link/pc1:eth0--router1:eth1"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "params", "expected"),
    [
        (
            "bgp_max_prefix_exceeded",
            {"receiver_name": "atlam5", "peer_name": "atlang"},
            ("node/atlam5", "node/atlang"),
        ),
        (
            "flow_rule_loop",
            {"host_name": "leaf1", "host_name_2": "spine1"},
            ("node/leaf1", "node/spine1"),
        ),
        (
            "ospf_duplicate_router_id",
            {"host_name": "atlam5"},
            ("node/atlam5", "node/chinng"),
        ),
        *(
            (
                fault,
                {"host_name": "atlam5", "intf_name": "eth0"},
                ("interface/atlam5/eth0", "interface/atlang/eth0"),
            )
            for fault in ("ospf_hello_interval_mismatch", "ospf_network_type_mismatch")
        ),
    ],
)
def test_symmetric_fault_scores_either_declared_endpoint(fault, params, expected):
    cls = get_problem_class(fault)
    assert cls.root_cause_resource_match == "any"
    env = (
        load_offline_net_env(
            "isp_abilene", "s", igp="ospf", bgp_mode="none", backend="kathara"
        )
        if fault.startswith("ospf_")
        else _Env(())
    )
    truth = build_ground_truth(cls(None), params, env).model_dump(mode="json")
    endpoints = truth["root_causes"]
    assert tuple(item["resource_id"] for item in endpoints) == expected
    for endpoint in endpoints:
        scores = score_rca({"root_causes": [endpoint]}, truth)
        for metric in ("rca", "localization", "fault_type"):
            assert scores[f"{metric}_f1"] == 1.0


@pytest.mark.contract
class RootCauseSchemaContractTest:
    """Ground-truth v3 schema contracts (canonical sort, healthy baseline)."""

    def test_submit_shape_resource_id(self) -> None:
        cause = RootCause(
            resource_id="link/pc1:eth0--router1:eth0", fault_type="link_down"
        )
        assert cause.resource is not None
        assert cause.resource.id == "link/pc1:eth0--router1:eth0"
        assert cause.pair_key() == ("link/pc1:eth0--router1:eth0", "link_down")

    def test_canonical_sort(self) -> None:
        items = [
            RootCause(resource=node_resource("b"), fault_type="host_missing_ip"),
            RootCause(resource=node_resource("a"), fault_type="host_missing_ip"),
        ]
        dumped = canonical_root_causes(items)
        assert dumped[0]["resource"] == {"kind": "node", "node": "a"}
        assert dumped[1]["resource"] == {"kind": "node", "node": "b"}

    def test_healthy_empty(self) -> None:
        gt = healthy_ground_truth()
        assert gt.is_anomaly is False
        assert gt.root_causes == []
        assert gt.failure_domain == ""

    def test_resource_roundtrip(self) -> None:
        original = interface_resource("leaf1", "e1-1")
        parsed = FaultResource.model_validate(original.model_dump())
        assert parsed.id == original.id

    def test_resource_from_id_contract(self) -> None:
        assert resource_from_id("node/pc1").id == "node/pc1"
        assert resource_from_id("interface/pc1/eth0").id == "interface/pc1/eth0"
        assert (
            resource_from_id("link/pc1:eth0--router1:eth0").id
            == "link/pc1:eth0--router1:eth0"
        )


@pytest.mark.contract
class LinkInventoryHelpersTest:
    def test_canonical_link_name_sorts_tps(self) -> None:
        assert (
            canonical_link_name(("router1:eth0", "pc1:eth0"))
            == "pc1:eth0--router1:eth0"
        )

    def test_link_containing_endpoint_p2p(self) -> None:
        env = _Env(("pc1:eth0", "router1:eth0"))
        resource = link_containing_endpoint(env, "pc1", "eth0")
        assert resource == link_resource("pc1:eth0--router1:eth0")

    def test_link_containing_endpoint_missing(self) -> None:
        env = _Env(("pc1:eth0", "router1:eth0"))
        with pytest.raises(UnresolvedRootCauseError, match="No link contains"):
            link_containing_endpoint(env, "ghost", "eth0")

    def test_kathara_default_link_target_excludes_management_port(self) -> None:
        from nika.telemetry import management

        env = load_offline_net_env("dc_clos", "s")
        target = select_host_interface(env, "leaf_1", last=True)
        plan = management.attach(env, ("prometheus",))
        mgmt = plan["devices"]["leaf_1"]["mgmt_iface"]
        assert mgmt != target
        assert select_host_interface(env, "leaf_1", last=True) == target
        with pytest.raises(UnresolvedRootCauseError, match="No link contains"):
            link_containing_endpoint(env, "leaf_1", mgmt)

    @pytest.mark.parametrize("device_profile", ["nokia_srlinux", "sonic"])
    def test_containerlab_default_interface_is_the_first_data_port(
        self, device_profile: str
    ) -> None:
        from nika.problems.rca.inventory import load_offline_net_env

        env = load_offline_net_env("min3clos", device_profile=device_profile)
        router_port = "e1-1" if device_profile == "nokia_srlinux" else "eth1"
        assert resolve_default_intf("eth0", env, "leaf1") == router_port
        assert select_host_interface(env, "spine", last=True) == router_port
        assert resolve_default_intf("eth0", env, "client1") == "eth1"
        assert link_containing_endpoint(env, "leaf1", "eth0") == link_resource(
            f"leaf1:{router_port}--spine:{router_port}"
        )
        assert resolve_default_intf("eth2", env, "leaf1") == "eth2"
        # Kathara data interfaces start at eth0.
        assert resolve_default_intf("eth0", _Env(("pc1:eth1", "r1:eth1")), "pc1") == (
            "eth0"
        )

    def test_kernel_data_interface_selects_data_plane_not_management(self) -> None:
        from nika.problems.rca.inventory import load_offline_net_env
        from nika.runtime.spec import NodeIdentity, NodeRole

        kathara = _Env(("atlam5:eth0", "pc_atlam5:eth0"))
        assert kernel_data_interface(kathara, "atlam5", "eth0") == "eth0"
        assert kernel_data_interface(kathara, "pc_atlam5") == "eth0"

        sonic = load_offline_net_env(
            "isp_dfn-bwin", backend="containerlab", device_profile="sonic"
        )
        assert kernel_data_interface(sonic, "berlin", "eth1") == "Ethernet0"
        assert kernel_data_interface(sonic, "berlin", "eth2") == "Ethernet4"
        assert kernel_data_interface(sonic, "berlin", "eth0") == "Ethernet0"
        assert kernel_data_interface(sonic, "berlin", "Ethernet8") == "Ethernet8"
        assert kernel_data_interface(sonic, "pc_berlin", "eth1") == "eth1"
        assert kernel_data_interface(sonic, "pc_berlin", "eth0") == "eth1"
        assert kernel_data_interface(sonic, "pc_berlin") == "eth1"

        stub = _Env(("berlin:eth1", "frankfurt:eth1"), backend="containerlab")
        stub.device_profile = "sonic"
        stub.machine_identities = {
            "berlin": NodeIdentity(
                role=NodeRole.ROUTER, capabilities=("linux", "sonic")
            ),
            "frankfurt": NodeIdentity(
                role=NodeRole.ROUTER, capabilities=("linux", "sonic")
            ),
        }
        assert kernel_data_interface(stub, "berlin", "eth1") == "Ethernet0"

    def test_catalog_emits_links(self) -> None:
        env = _Env(("pc1:eth0", "router1:eth0"))
        ids = {item.id for item in catalog_resources(env)}
        assert "link/pc1:eth0--router1:eth0" in ids
        assert "interface/pc1/eth0" in ids
        assert "node/pc1" in ids


@pytest.mark.contract
@pytest.mark.contract
@pytest.mark.parametrize("split", ["dev", "test"])
def test_submission_owner_kind_matches_default_release_ground_truth(split) -> None:
    """The submit prompt's owner_kind hint must name the GT resource kind."""
    from nika.problems.ownership import owner_kind_for_fault
    from nika.workflows.benchmark.release import resolve_cases

    owner_for_kind = {
        "node": "node_or_k8s",
        "k8s": "node_or_k8s",
        "interface": "interface",
        "link": "link",
    }
    mismatches = set()
    for case in resolve_cases(split=split):
        for cause in case.get("root_causes") or []:
            fault_type = cause["fault_type"]
            gt_owner = owner_for_kind[cause["resource"]["kind"]]
            if owner_kind_for_fault(fault_type) != gt_owner:
                mismatches.add((fault_type, gt_owner))
    assert not mismatches


@pytest.mark.contract
@pytest.mark.parametrize("split", ["dev", "test"])
def test_release_ground_truth_is_in_submission_catalog(split) -> None:
    """submit rejects ids outside the catalog, so every GT resource must be listed."""
    from nika.problems.rca.inventory import load_offline_net_env
    from nika.workflows.benchmark.release import resolve_cases

    deploy_keys = ("igp", "bgp_mode", "rpki", "backend", "device_profile")
    catalogs: dict[tuple, set[str]] = {}
    missing = set()
    for case in resolve_cases(split=split):
        deploy = {k: case[k] for k in deploy_keys if case.get(k) is not None}
        key = (case["scenario"], case.get("topo_size") or "", *sorted(deploy.items()))
        if key not in catalogs:
            env = load_offline_net_env(key[0], key[1], **deploy, release="0.2.0")
            catalogs[key] = {item.id for item in catalog_resources(env)}
        for cause in case.get("root_causes") or []:
            resource_id = RootCause.model_validate(cause).resource_id
            # k8s objects come from the live cluster, not the offline topology.
            if not resource_id.startswith("k8s/") and resource_id not in catalogs[key]:
                missing.add((case["scenario"], case["problem"], resource_id))
    assert not missing


@pytest.mark.contract
@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_ingress_failures_have_disjoint_submittable_targets(size, monkeypatch):
    from nika.workflows.agent import submission
    from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params

    row = {"scenario_name": "k8s_lab", "scenario_topo_size": size}
    monkeypatch.setattr(submission.SessionStore, "get_session", lambda self, sid: row)
    monkeypatch.setattr(submission, "_live_k8s_objects", lambda row: ([], []))
    catalog = submission.load_submission_catalog("test")
    ids = {item["id"] for item in catalog["resources"]}
    targets = {"weather-ns/weather-ingress", "word-ns/word-ingress"}
    for problem in ("k8s_ingress_class_mismatch", "k8s_ingress_rate_limit_misconfig"):
        options = enumerate_inject_params(problem, "k8s_lab", size)
        assert {option["ingress_ref"] for option in options} == targets
        for option in options:
            truth = ground_truth_for_case(
                problem=problem, scenario="k8s_lab", topo_size=size, params=option
            )
            expected = f"k8s/Ingress/{option['ingress_ref']}"
            assert [cause.resource_id for cause in truth.root_causes] == [expected]
            assert expected in ids
