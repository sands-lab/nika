from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.evaluator.scoring import score_rca
from nika.failures.base import Failure, FailureDomain, HostFailure
from nika.failures.multi import MultiFault, MultiFaultParams
from nika.failures.rca import (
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
from nika.failures.rca.inventory import (
    canonical_link_name,
    catalog_resources,
    kernel_data_interface,
    link_containing_endpoint,
    load_offline_net_env,
    resolve_default_intf,
    select_host_interface,
    snapshot_target_topology,
)
from nika.failures.rca.materialize import ground_truth_for_case
from nika.failures.registry import (
    failure_classes,
    failure_names,
    get_failure_class,
)
from nika.runtime.base import RuntimeCapabilityError
from nika.workflows.benchmark.migrate import materialize_case


class _Env:
    def __init__(self, endpoints: tuple[str, ...], backend: str = "kathara"):
        self.backend = backend
        self.lab = None
        self._spec = SimpleNamespace(links=[SimpleNamespace(endpoints=endpoints)])

    def get_lab_spec(self):
        return self._spec

    def get_topology(self):
        return [link.endpoints[:2] for link in self._spec.links]


def _single_resource(
    failure: str, params: dict, env: _Env | None = None
) -> FaultResource:
    truth = ground_truth_for_case(
        failure=failure, params=params, scenario="simple_bgp", net_env=env
    )
    (cause,) = truth.root_causes
    assert cause.fault_type == failure
    assert cause.resource is not None
    return cause.resource


@pytest.mark.contract
class ResourceMappingTest:
    def test_every_failure_declares_a_domain_and_resource_mapping(self) -> None:
        failures = failure_classes()
        assert failures and set(failures) == set(failure_names())
        for name, cls in failures.items():
            assert cls.META is not None, name
            assert set(cls.taxonomy_metadata()) == {"failure_domain"}, name
            assert cls.__module__.startswith(
                f"nika.failures.{cls.META.failure_domain}."
            ), name
            assert cls.META.failure_domain in FailureDomain, name
            owner = next(
                base for base in cls.__mro__ if "root_cause_resources" in vars(base)
            )
            mapping = cls.root_cause_resources
            assert mapping is not Failure.root_cause_resources, name
            if owner is not cls:
                assert all(
                    getattr(base, "META", None) is None for base in cls.__mro__[1:]
                ), name
            if mapping is HostFailure.root_cause_resources:
                assert HostFailure in cls.__bases__, name
                assert "host_name" in cls.Params.model_fields, name
                target = cls.Params.model_construct(host_name="r1")
                assert cls(None).root_cause_resources(target) == [
                    node_resource("r1")
                ], name
            else:
                assert owner.__module__ == cls.__module__, name

    def test_link_quality_is_link_even_on_lan(self) -> None:
        env = _Env(
            ("pc1:eth0", "pc2:eth0", "r1:eth0", "a:eth0", "b:eth0", "c:eth0", "d:eth0")
        )
        resource = _single_resource("link_packet_corruption", {"host_name": "pc1"}, env)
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
            failure=fault, params=params, scenario="dc_clos", net_env=env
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

    def test_dhcp_client_is_not_a_root_cause(self) -> None:
        env = _Env(("pc1:eth0", "dhcp:eth0"))
        resource = _single_resource(
            "dhcp_missing_subnet",
            {"host_name": "dhcp", "host_name_2": "pc1"},
            env,
        )
        assert resource.id == "node/dhcp"

    def test_ip_conflict_marks_mutated_interface_only(self) -> None:
        env = _Env(("pc1:eth0", "pc2:eth0"))
        resource = _single_resource(
            "host_ip_conflict",
            {"host_name": "pc1", "host_name_2": "pc2"},
            env,
        )
        assert resource.id == "interface/pc2/eth0"

    @pytest.mark.parametrize(
        ("fault", "params"),
        [
            ("wireguard_peer_key_misconfiguration", {}),
            (
                "wireguard_allowed_ips_misconfiguration",
                {"target_prefix": "10.0.20.0/24"},
            ),
        ],
    )
    def test_wireguard_credits_tunnel_interface(self, fault, params):
        env = _Env(("br1_edge:eth0", "hq_edge:eth0"))
        inject = {"host_name": "br1_edge", "intf_name": "wg_hq", **params}
        assert get_failure_class(fault).root_cause_name == fault
        resource = _single_resource(fault, inject, env)
        assert resource.node == "br1_edge"
        assert resource.id == "interface/br1_edge/wg_hq"

    @pytest.mark.parametrize(
        ("fault", "params", "expected"),
        [
            (
                "k8s_networkpolicy_deny",
                {
                    "namespace": "word-ns",
                    "policy_name": "nika-deny-ingress",
                    "pod_selector": "app=word",
                    "symptom_url": "http://datacenter.com/word",
                    "control_url": "http://datacenter.com/weather?location=London",
                },
                "k8s/NetworkPolicy/word-ns/nika-deny-ingress",
            ),
            (
                "k8s_vxlan_neighbor_stale",
                {"control_node": "n1", "node_name": "n2", "peer_name": "n1"},
                "node/n2",
            ),
            (
                "k8s_coredns_isolated",
                {"control_node": "n1", "node_name": "n1"},
                "node/n1",
            ),
        ],
    )
    def test_kubernetes_credits_the_mutated_policy_or_node(
        self, fault, params, expected
    ):
        env = _Env(("n1:eth0", "n2:eth0"))
        assert _single_resource(fault, params, env).id == expected

    def test_web_dos_credits_the_attacker(self) -> None:
        env = _Env(("web:eth0", "atk:eth0"))
        resource = _single_resource(
            "web_dos_attack",
            {"host_name": "web1", "attacker_device": "pc1"},
            env,
        )
        assert resource.id == "node/pc1"

    def test_typed_target_and_overrides_replace_the_previous_root_cause(self):
        env = load_offline_net_env("simple_bgp")
        cls = get_failure_class("link_down")
        target = cls.Params(host_name="pc1")
        link = cls(None)
        link.net_env = env
        assert link.lab_backend == env.backend
        with pytest.raises(RuntimeCapabilityError, match="running lab"):
            _ = link.runtime
        for params, overrides, expected in [
            ({"host_name": "pc2"}, {}, "pc2:eth0--router2:eth1"),
            (target, {}, "pc1:eth0--router1:eth1"),
            (target, {"host_name": "pc2"}, "pc2:eth0--router2:eth1"),
        ]:
            link.parse_params(params, **overrides)
            truth = link.get_ground_truth()
            assert truth.is_anomaly and truth.failure_domain == "link_interface"
            (cause,) = truth.root_causes
            assert cause.fault_type == "link_down"
            assert (
                cause.resource.kind == "link"
                and cause.resource.id == f"link/{expected}"
            )
        with pytest.raises(ValueError, match="host_name"):
            link.parse_params(target, host_name=None)
        assert target.host_name == "pc1"
        assert link.get_ground_truth() == truth

    def test_multi_root_cause(self):
        env = load_offline_net_env("simple_bgp")
        names = ["link_down", "host_missing_ip"]
        faults = [get_failure_class(name)(None) for name in names]
        for fault in faults:
            fault.net_env = env
        multi = MultiFault(faults, None)
        inputs = {name: {"host_name": "pc1"} for name in names}
        offline = materialize_case(
            {"scenario": "simple_bgp", "failures": names, "inject": inputs}
        )
        typed = MultiFaultParams(
            sub_params={
                name: fault.Params(**inputs[name])
                for name, fault in zip(names, faults, strict=True)
            }
        )
        multi.resolve_params(typed)
        truth = multi.get_ground_truth()
        assert truth.failure_domain == "multiple_faults"
        assert [item.fault_type for item in truth.root_causes] == names
        assert canonical_root_causes(truth.root_causes) == offline["root_causes"]
        with pytest.raises(ValueError, match="host_name"):
            multi.resolve_params(typed, **{"host_missing_ip.host_name": None})
        with pytest.raises(ValueError, match="host_name"):
            multi.resolve_events(["a", "b"], [{"host_name": "pc2"}, {}])
        assert multi.get_ground_truth() == truth
        assert [label for label, _, _ in multi.parts()] == names
        updated = multi.resolve_params(inputs, link_down={"intf_name": "eth1"})
        assert updated.sub_params["link_down"].host_name == "pc1"
        assert updated.sub_params["link_down"].intf_name == "eth1"

    def test_unknown_failure_unresolved(self) -> None:
        with pytest.raises(UnresolvedRootCauseError):
            _single_resource("not_a_real_fault", {}, _Env(("a:eth0", "b:eth0")))

    @pytest.mark.parametrize(
        "fault", ["link_down", "link_flap", "link_capacity_bottleneck"]
    )
    def test_simple_bgp_cable_faults_identify_the_same_link(self, fault) -> None:
        resource = _single_resource(fault, {"host_name": "pc1", "intf_name": "eth0"})
        assert resource.id == "link/pc1:eth0--router1:eth1"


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
    cls = get_failure_class(fault)
    assert cls.root_cause_resource_match == "any"
    env = (
        load_offline_net_env(
            "isp_abilene", "s", igp="ospf", bgp_mode="none", backend="kathara"
        )
        if fault.startswith("ospf_")
        else _Env(())
    )
    truth = ground_truth_for_case(
        failure=fault,
        params=params,
        scenario="isp_abilene" if fault.startswith("ospf_") else "simple_bgp",
        net_env=env,
    ).model_dump(mode="json")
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

    def test_resource_ids_survive_serialization(self):
        for identifier in (
            "node/pc1",
            "interface/pc1/eth0",
            "link/pc1:eth0--router1:eth0",
        ):
            resource = resource_from_id(identifier)
            assert resource.id == identifier
            assert FaultResource.model_validate(resource.model_dump()).id == identifier
        original = interface_resource("leaf1", "e1-1")
        assert FaultResource.model_validate(original.model_dump()).id == original.id


@pytest.mark.contract
class LinkInventoryHelpersTest:
    def test_link_lookup_and_catalog_use_the_same_canonical_name(self):
        env = _Env(("pc1:eth0", "router1:eth0"))
        name = "pc1:eth0--router1:eth0"
        assert canonical_link_name(("router1:eth0", "pc1:eth0")) == name
        assert link_containing_endpoint(env, "pc1", "eth0") == link_resource(name)
        ids = {item.id for item in catalog_resources(env)}
        assert {f"link/{name}", "interface/pc1/eth0", "node/pc1"} <= ids
        with pytest.raises(UnresolvedRootCauseError, match="No link contains"):
            link_containing_endpoint(env, "ghost", "eth0")

    def test_offline_links_keep_all_lan_members_and_reject_ambiguity(self) -> None:
        env = _Env(("a:eth0", "b:eth0", "c:eth0"))
        expected = link_containing_endpoint(env, "c", "eth0")
        snapshot_target_topology(env)
        assert link_containing_endpoint(env, "c", "eth0") == expected
        env.get_lab_spec().links.append(SimpleNamespace(endpoints=("c:eth0", "d:eth0")))
        snapshot_target_topology(env)
        with pytest.raises(UnresolvedRootCauseError, match="multiple links"):
            link_containing_endpoint(env, "c", "eth0")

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
        env = load_offline_net_env("min3clos", device_profile=device_profile)
        router_port = "e1-1" if device_profile == "nokia_srlinux" else "eth1"
        assert resolve_default_intf("eth0", env, "leaf1") == router_port
        assert select_host_interface(env, "spine", last=True) == router_port
        assert resolve_default_intf("eth0", env, "client1") == "eth1"
        assert link_containing_endpoint(env, "leaf1", "eth0") == link_resource(
            f"leaf1:{router_port}--spine:{router_port}"
        )
        assert resolve_default_intf("eth2", env, "leaf1") == "eth2"

    def test_kernel_data_interface_selects_data_plane_not_management(self) -> None:
        from nika.runtime.spec import NodeIdentity, NodeRole

        # Kathara data interfaces start at eth0.
        assert resolve_default_intf("eth0", _Env(("pc1:eth1", "r1:eth1")), "pc1") == (
            "eth0"
        )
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


@pytest.mark.contract
def test_working_cases_have_valid_targets_and_submittable_causes(
    working_cases: list[dict],
) -> None:
    """Check the injection, owner hint and submission catalog on the same deployment."""
    from collections import defaultdict

    from nika.failures.ownership import owner_kind_for_fault
    from nika.incident import is_healthy_case
    from nika.net_env.deploy_options import OPTION_KEYS
    from nika.workflows.benchmark.inject_resolve import (
        TargetInventory,
        validate_benchmark_case,
    )

    owner_for_kind = {
        "node": "node_or_k8s",
        "k8s": "node_or_k8s",
        "interface": "interface",
        "link": "link",
    }
    groups = defaultdict(list)
    for case in working_cases:
        options = tuple((k, case[k]) for k in OPTION_KEYS if k in case)
        groups[case["scenario"], case.get("topo_size") or "", options].append(case)
    assert groups
    for (scenario, size, options), cases in groups.items():
        deploy = dict(options) or None
        inventory = TargetInventory.from_deployment(
            scenario, size, deploy_options=deploy
        )
        snapshot_target_topology(inventory.net_env)
        catalog = {resource.id for resource in catalog_resources(inventory.net_env)}
        for case in cases:
            fault = case["failure"]
            if not is_healthy_case(fault):
                validate_benchmark_case(
                    scenario,
                    fault,
                    dict(case.get("inject") or {}),
                    size,
                    deploy_options=deploy,
                    inventory=inventory,
                )
            for cause in case.get("root_causes") or []:
                kind = cause["resource"]["kind"]
                owner = owner_for_kind[kind]
                assert owner_kind_for_fault(cause["fault_type"]) == owner, case
                identifier = RootCause.model_validate(cause).resource_id
                # Kubernetes objects are discovered on the running cluster.
                if not identifier.startswith("k8s/"):
                    assert identifier in catalog, case


@pytest.mark.contract
@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_ingress_failures_have_disjoint_submittable_targets(size, monkeypatch):
    from nika.mcp import submission
    from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params

    row = {"scenario_name": "k8s_lab", "scenario_topo_size": size}
    monkeypatch.setattr(submission.SessionStore, "get_session", lambda self, sid: row)
    monkeypatch.setattr(submission, "_live_k8s_objects", lambda row: ([], []))
    catalog = submission.load_submission_catalog("test")
    ids = {item["id"] for item in catalog["resources"]}
    targets = {"weather-ns/weather-ingress", "word-ns/word-ingress"}
    for failure in ("k8s_ingress_class_mismatch", "k8s_ingress_rate_limit_misconfig"):
        options = enumerate_inject_params(failure, "k8s_lab", size)
        assert {option["ingress_ref"] for option in options} == targets
        for option in options:
            truth = ground_truth_for_case(
                failure=failure, scenario="k8s_lab", topo_size=size, params=option
            )
            expected = f"k8s/Ingress/{option['ingress_ref']}"
            assert [cause.resource_id for cause in truth.root_causes] == [expected]
            assert expected in ids
