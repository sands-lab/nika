"""Regression tests for symmetric peer ground truth and legacy release preservation."""

from __future__ import annotations

import pytest

from nika.evaluator.scoring import score_rca, score_rca_for_release
from nika.problems.rca.inventory import load_offline_net_env
from nika.problems.rca.materialize import ground_truth_for_case
from nika.problems.registry import get_problem_class

pytestmark = pytest.mark.unit


class _StubSpec:
    def __init__(self, *links: tuple[str, ...]):
        self.links = [
            type("Link", (), {"endpoints": endpoints})() for endpoints in links
        ]


class _StubEnv:
    def __init__(
        self,
        *links: tuple[str, ...],
        routers: list[str] | None = None,
        backend: str = "kathara",
    ):
        self.backend = backend
        self.lab = None
        self.routers = list(routers or [])
        self._spec = _StubSpec(*links)

    def get_lab_spec(self):
        return self._spec


def _assert_any_scores(
    truth_dump: dict, fault: str, accepted: list[str], rejected: str
) -> None:
    assert [rc["resource_id"] for rc in truth_dump["root_causes"]] == accepted
    for resource_id in accepted:
        scores = score_rca(
            {"root_causes": [{"resource_id": resource_id, "fault_type": fault}]},
            truth_dump,
        )
        for metric in ("rca", "localization", "fault_type"):
            assert scores[f"{metric}_f1"] == 1.0
    wrong = score_rca(
        {"root_causes": [{"resource_id": rejected, "fault_type": fault}]},
        truth_dump,
    )
    assert wrong["rca_f1"] == 0.0
    assert wrong["localization_f1"] == 0.0
    if len(accepted) == 2:
        both = score_rca(
            {
                "root_causes": [
                    {"resource_id": resource_id, "fault_type": fault}
                    for resource_id in accepted
                ]
            },
            truth_dump,
        )
        assert both["rca_precision"] == 0.5
        assert both["rca_recall"] == 1.0


@pytest.mark.parametrize(
    ("fault", "scenario", "topo_size", "params", "primary", "peer"),
    [
        (
            "bgp_asn_misconfig",
            "min3clos",
            "",
            {"host_name": "leaf1"},
            "node/leaf1",
            "node/spine",
        ),
        (
            "bgp_ttl_security_mismatch",
            "min3clos",
            "",
            {"host_name": "leaf1"},
            "node/leaf1",
            "node/spine",
        ),
        (
            "bgp_md5_password_mismatch",
            "dc_clos",
            "s",
            {"host_name": "leaf_1"},
            "node/leaf_1",
            "node/spine_1",
        ),
        (
            "mac_address_conflict",
            "campus_lan",
            "s",
            {"host_name": "web_server_1", "host_name_2": "web_server_0"},
            "interface/web_server_1/eth0",
            "interface/web_server_0/eth0",
        ),
    ],
)
def test_published_020_preserves_single_endpoint_all_attribution(
    fault: str,
    scenario: str,
    topo_size: str,
    params: dict[str, str],
    primary: str,
    peer: str,
) -> None:
    cls_020 = get_problem_class(fault, scenario, "0.2.0")
    assert cls_020 is not None
    assert cls_020.root_cause_resource_match == "all"

    truth = ground_truth_for_case(
        problem=fault,
        params=params,
        scenario=scenario,
        topo_size=topo_size,
        release="0.2.0",
    ).model_dump(mode="json")
    assert [rc["resource_id"] for rc in truth["root_causes"]] == [primary]

    assert (
        score_rca_for_release(
            {"root_causes": [{"resource_id": primary, "fault_type": fault}]},
            truth,
            release="0.2.0",
        )["rca_f1"]
        == 1.0
    )
    assert (
        score_rca_for_release(
            {"root_causes": [{"resource_id": peer, "fault_type": fault}]},
            truth,
            release="0.2.0",
        )["rca_f1"]
        == 0.0
    )


@pytest.mark.parametrize("release", ["0.1.0", "0.2.0"])
@pytest.mark.parametrize(
    ("fault", "env_factory", "params", "expected_id"),
    [
        (
            "bgp_asn_misconfig",
            lambda: _StubEnv(("r1:eth0", "r2:eth0"), routers=["r1", "r2"]),
            {"host_name": "r1"},
            "node/r1",
        ),
        (
            "bgp_ttl_security_mismatch",
            lambda: _StubEnv(("r1:eth0", "r2:eth0"), routers=["r1", "r2"]),
            {"host_name": "r1"},
            "node/r1",
        ),
        (
            "bgp_md5_password_mismatch",
            lambda: _StubEnv(("r1:eth0", "r2:eth0"), routers=["r1", "r2"]),
            {"host_name": "r1"},
            "node/r1",
        ),
        (
            "mac_address_conflict",
            lambda: _StubEnv(("pc1:eth0", "pc2:eth0")),
            {"host_name": "pc1", "host_name_2": "pc2"},
            "interface/pc1/eth0",
        ),
    ],
)
def test_live_instance_legacy_guard_keeps_single_endpoint(
    monkeypatch,
    release: str,
    fault: str,
    env_factory,
    params: dict[str, str],
    expected_id: str,
) -> None:
    cls = get_problem_class(fault)
    assert cls is not None
    monkeypatch.setattr(cls, "init_runtime", lambda *args, **kwargs: None)
    instance = cls("dc_clos", environment_release=release)
    instance.net_env = env_factory()
    parsed = instance.parse_params(params)
    resources = instance.root_cause_resources(parsed)
    assert [r.id for r in resources] == [expected_id]


@pytest.mark.parametrize("release", [None, "0.3.0"])
def test_bgp_asn_misconfig_symmetric_on_single_peer_and_unique_on_multi_peer(
    release: str | None,
) -> None:
    cls = get_problem_class("bgp_asn_misconfig", "min3clos", release)
    assert cls is not None
    assert cls.root_cause_resource_match == "any"

    single_peer_truth = ground_truth_for_case(
        problem="bgp_asn_misconfig",
        params={"host_name": "leaf1"},
        scenario="min3clos",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        single_peer_truth,
        "bgp_asn_misconfig",
        ["node/leaf1", "node/spine"],
        "node/leaf2",
    )

    multi_peer_truth = ground_truth_for_case(
        problem="bgp_asn_misconfig",
        params={"host_name": "spine"},
        scenario="min3clos",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        multi_peer_truth,
        "bgp_asn_misconfig",
        ["node/spine"],
        "node/leaf1",
    )

    clos_truth = ground_truth_for_case(
        problem="bgp_asn_misconfig",
        params={"host_name": "leaf_1"},
        scenario="dc_clos",
        topo_size="s",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        clos_truth,
        "bgp_asn_misconfig",
        ["node/leaf_1"],
        "node/spine_1",
    )


@pytest.mark.parametrize("release", [None, "0.3.0"])
def test_bgp_ttl_security_mismatch_symmetric_only_when_single_session_affected(
    release: str | None,
) -> None:
    cls = get_problem_class("bgp_ttl_security_mismatch", "min3clos", release)
    assert cls is not None
    assert cls.root_cause_resource_match == "any"

    single_peer_env = _StubEnv(("r1:eth0", "r2:eth0"), routers=["r1", "r2"])
    single_truth = ground_truth_for_case(
        problem="bgp_ttl_security_mismatch",
        params={"host_name": "r1"},
        scenario="dc_clos",
        net_env=single_peer_env,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        single_truth,
        "bgp_ttl_security_mismatch",
        ["node/r1", "node/r2"],
        "node/r3",
    )

    # FRR enables ttl-security on all neighbors of atlang (both iBGP and eBGP),
    # so atlang is uniquely identifiable.
    abilene_frr = load_offline_net_env(
        "isp_abilene", "s", igp="ospf", bgp_mode="ebgp", release=release
    )
    frr_truth = ground_truth_for_case(
        problem="bgp_ttl_security_mismatch",
        params={"host_name": "atlang"},
        scenario="isp_abilene",
        net_env=abilene_frr,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        frr_truth,
        "bgp_ttl_security_mismatch",
        ["node/atlang"],
        "node/iplsng",
    )

    # IOS XR enables ttl-security only on eBGP neighbors; atlang has one eBGP peer.
    abilene_xr = load_offline_net_env(
        "isp_abilene",
        "s",
        igp="ospf",
        bgp_mode="ebgp",
        device_profile="iosxr",
        release=release,
    )
    xr_truth = ground_truth_for_case(
        problem="bgp_ttl_security_mismatch",
        params={"host_name": "atlang"},
        scenario="isp_abilene",
        net_env=abilene_xr,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        xr_truth,
        "bgp_ttl_security_mismatch",
        ["node/atlang", "node/iplsng"],
        "node/atlam5",
    )

    clos_truth = ground_truth_for_case(
        problem="bgp_ttl_security_mismatch",
        params={"host_name": "leaf_1"},
        scenario="dc_clos",
        topo_size="s",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        clos_truth,
        "bgp_ttl_security_mismatch",
        ["node/leaf_1"],
        "node/spine_1",
    )


@pytest.mark.parametrize("release", [None, "0.3.0"])
def test_bgp_md5_password_mismatch_credits_single_modified_session_endpoints(
    release: str | None,
) -> None:
    cls = get_problem_class("bgp_md5_password_mismatch", "dc_clos", release)
    assert cls is not None
    assert cls.root_cause_resource_match == "any"

    # ISP inventory: default lowest IPv4 neighbor of muenchen is 10.255.0.1 (berlin).
    dfn = load_offline_net_env(
        "isp_dfn-bwin", "s", igp="ospf", bgp_mode="ibgp_rr", release=release
    )
    default_truth = ground_truth_for_case(
        problem="bgp_md5_password_mismatch",
        params={"host_name": "muenchen"},
        scenario="isp_dfn-bwin",
        net_env=dfn,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        default_truth,
        "bgp_md5_password_mismatch",
        ["node/muenchen", "node/berlin"],
        "node/hamburg",
    )

    # Explicit neighbor_ip resolves its exact peer (10.255.0.2 -> frankfurt).
    explicit_truth = ground_truth_for_case(
        problem="bgp_md5_password_mismatch",
        params={"host_name": "muenchen", "neighbor_ip": "10.255.0.2"},
        scenario="isp_dfn-bwin",
        net_env=dfn,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        explicit_truth,
        "bgp_md5_password_mismatch",
        ["node/muenchen", "node/frankfurt"],
        "node/berlin",
    )

    # routing_design (dc_clos): lowest IPv4 neighbor of leaf_1 is spine_1.
    clos_truth = ground_truth_for_case(
        problem="bgp_md5_password_mismatch",
        params={"host_name": "leaf_1"},
        scenario="dc_clos",
        topo_size="s",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        clos_truth,
        "bgp_md5_password_mismatch",
        ["node/leaf_1", "node/spine_1"],
        "node/spine_2",
    )

    # Fallback without inventory/design: symmetric for 1 peer, host-only for >1 peers.
    single_stub = _StubEnv(("r1:eth0", "r2:eth0"), routers=["r1", "r2"])
    single_truth = ground_truth_for_case(
        problem="bgp_md5_password_mismatch",
        params={"host_name": "r1"},
        scenario="dc_clos",
        net_env=single_stub,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        single_truth,
        "bgp_md5_password_mismatch",
        ["node/r1", "node/r2"],
        "node/r3",
    )

    multi_stub = _StubEnv(
        ("r1:eth0", "r2:eth0"),
        ("r1:eth1", "r3:eth0"),
        routers=["r1", "r2", "r3"],
    )
    multi_truth = ground_truth_for_case(
        problem="bgp_md5_password_mismatch",
        params={"host_name": "r1"},
        scenario="dc_clos",
        net_env=multi_stub,
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        multi_truth,
        "bgp_md5_password_mismatch",
        ["node/r1"],
        "node/r2",
    )


@pytest.mark.parametrize("release", [None, "0.3.0"])
def test_mac_address_conflict_credits_either_conflicting_interface(
    release: str | None,
) -> None:
    cls = get_problem_class("mac_address_conflict", "campus_lan", release)
    assert cls is not None
    assert cls.root_cause_resource_match == "any"

    truth = ground_truth_for_case(
        problem="mac_address_conflict",
        params={"host_name": "web_server_1", "host_name_2": "web_server_0"},
        scenario="campus_lan",
        topo_size="s",
        release=release,
    ).model_dump(mode="json")
    _assert_any_scores(
        truth,
        "mac_address_conflict",
        ["interface/web_server_1/eth0", "interface/web_server_0/eth0"],
        "interface/pc_1_1_1_1/eth0",
    )


def test_bgp_md5_select_neighbor_prefers_expected_inventory_peer_over_lower_extra_ip() -> (
    None
):
    from nika.problems.routing_control_plane.bgp import (
        BGPMd5PasswordMismatch,
        BGPMd5PasswordMismatchParams,
    )

    dfn = load_offline_net_env(
        "isp_dfn-bwin", "s", igp="ospf", bgp_mode="ibgp_rr", release="0.3.0"
    )
    problem = object.__new__(BGPMd5PasswordMismatch)
    problem.net_env = dfn
    problem._legacy_release = False
    # Inventory lowest peer for muenchen is 10.255.0.1 (berlin); an extra
    # established peer with a lower IP (10.0.0.1) must not override it.
    problem._established = lambda _host: {"10.0.0.1", "10.255.0.1", "10.255.0.2"}

    params = BGPMd5PasswordMismatchParams(host_name="muenchen")
    selected = problem.select_neighbor(params)
    assert selected == "10.255.0.1"
    assert [r.id for r in problem.root_cause_resources(params)] == [
        "node/muenchen",
        "node/berlin",
    ]
