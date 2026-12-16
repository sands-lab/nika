"""Benchmark cases per router device profile (offline, no Docker)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from nika.failures.registry import get_failure_class
from nika.failures.support.router_ops import (
    failure_supports_profile,
    profile_fault_operations,
)
from nika.net_env.net_env_pool import deployment_needs_licensed_images
from nika.release.load_config import normalize_benchmark_row
from nika.workflows.benchmark import profile_validation as validation
from nika.workflows.benchmark.generate import (
    build_failure_cases,
    iter_failure_case_specs,
    native_benchmark_profiles,
)

pytestmark = pytest.mark.contract


def _profile_cases(failure, scenario, profile, **routing):
    return build_failure_cases(
        failure=failure,
        scenario=scenario,
        topo_size="s",
        isp_options={"device_profile": profile, **routing},
    )


@pytest.mark.parametrize("profile", ["frr", "iosxr", "routeros"])
def test_vrf_import_mismatch_targets_business_edges_in_each_deployment(profile):
    cases, _ = _profile_cases("vrf_route_target_mismatch", "enterprise_branch", profile)
    # IOS XR replaces providers only; its Site Edges still run FRR.
    assert cases
    assert all(case["inject"]["host_name"].endswith("_edge") for case in cases)


@pytest.mark.parametrize(
    ("scenario", "profile", "bgp_mode", "supported"),
    [
        ("dc_clos", "frr", None, False),
        ("dc_clos", "iosxr", None, False),
        ("dc_clos", "routeros", None, True),
        ("enterprise_branch", "iosxr", None, False),
        ("isp_arpanet196912", "routeros", "ebgp", True),
    ],
)
def test_ipv4_family_cases_require_a_platform_that_keeps_bgp_established(
    scenario, profile, bgp_mode, supported
):
    routing = dict(igp="ospf", bgp_mode=bgp_mode, rpki=False) if bgp_mode else {}
    cases, _ = _profile_cases(
        "bgp_address_family_not_activated", scenario, profile, **routing
    )
    assert bool(cases) is supported


@pytest.mark.parametrize(
    "failure", ["bgp_session_policy_missing", "bgp_address_family_not_activated"]
)
def test_native_only_bgp_compatibility_matches_generated_profiles(failure):
    failure_id = get_failure_class(failure)
    for profile in (None, "frr", "nokia_srlinux", "sonic"):
        assert not failure_id.is_compatible("isp_dfn-bwin/ebgp", profile)
    # ISP routers keep each other's host routes in the IGP without a BGP policy.
    on_isp = failure != "bgp_session_policy_missing"
    assert failure_id.is_compatible("isp_dfn-bwin/ebgp", "routeros") is on_isp
    assert not failure_id.is_compatible("isp_dfn-bwin/ebgp", "iosxr")
    scenarios = set()
    for _, scenario, _, options in iter_failure_case_specs(failure=failure):
        profile = (options or {}).get("device_profile", "frr")
        assert profile != "frr"
        if profile == "routeros":
            scenarios.add(scenario)
    assert "dc_clos" in scenarios
    assert ("isp_dfn-bwin" in scenarios) is on_isp


def test_compatibility_follows_the_vendor_fault_operations() -> None:
    # A failure needs every operation its native path uses; profiles offer
    # the operations their provider implements.
    assert {"bgp_asn", "set_bgp_asn"} <= profile_fault_operations("iosxr")
    asn = get_failure_class("bgp_asn_misconfig")
    assert failure_supports_profile(asn, "iosxr")
    assert failure_supports_profile(asn, "routeros") == (
        {"bgp_asn", "set_bgp_asn"} <= profile_fault_operations("routeros")
    )
    # Acting on the container interface needs no router operation.
    assert failure_supports_profile(get_failure_class("link_down"), "routeros")
    # TC on the container veth; RouterOS CHR still crosses it.
    blackhole = get_failure_class("device_flow_blackhole")
    assert blackhole.runs_on_device_profile("routeros")
    assert not blackhole.runs_on_device_profile("iosxr")
    # XRd drops the adjacency instead of staying Full but unrouted.
    mismatch = get_failure_class("ospf_network_type_mismatch")
    assert mismatch.runs_on_device_profile("routeros")
    assert not mismatch.runs_on_device_profile("iosxr")
    # Routing service control requires a complete provider lifecycle.
    routing_down = get_failure_class("routing_service_down")
    assert not failure_supports_profile(routing_down, "iosxr")
    assert not failure_supports_profile(routing_down, "routeros")
    # OSPF filters, OSPF interfaces and detached links run on every platform.
    for failure in ("ospf_acl_block", "ospf_neighbor_missing", "link_detach"):
        for profile in ("iosxr", "routeros", "sonic"):
            assert failure_supports_profile(get_failure_class(failure), profile)


def test_generation_expands_native_profiles_only_at_size_s() -> None:
    assert native_benchmark_profiles("dc_clos", "s") == ["iosxr", "routeros"]
    assert native_benchmark_profiles("dc_clos", "m") == []
    assert native_benchmark_profiles("campus_lan", "l") == []
    assert native_benchmark_profiles("isp_abilene") == ["iosxr", "routeros"]
    assert native_benchmark_profiles("isp_geant") == []  # topology tier m
    assert native_benchmark_profiles("isp_abilene_ebgp_rpki") == []
    generated = set()
    for _, scenario, size, options in iter_failure_case_specs(
        failure="link_down", env="dc_clos"
    ):
        assert scenario == "dc_clos"
        profile = (options or {}).get("device_profile")
        if profile in {"nokia_srlinux", "sonic"}:
            assert options["backend"] == "containerlab"
        generated.add((size, profile))
    assert generated == {
        ("s", "iosxr"),
        ("s", "routeros"),
        *(
            (size, profile)
            for size in ("s", "m", "l")
            for profile in (None, "nokia_srlinux", "sonic")
        ),
    }


def test_targets_avoid_native_routers_that_cannot_run_the_failure() -> None:
    # XRd cannot restore a shut-down process; only FRR leaves qualify.
    cases, rejected = _profile_cases("routing_service_down", "dc_clos", "iosxr")
    assert cases
    assert {row["inject"]["host_name"] for row in cases} == {
        "leaf_1",
        "leaf_2",
        "leaf_3",
        "leaf_4",
    }
    assert {row["inject"]["host_name"] for row in rejected} == {"spine_1", "spine_2"}
    cases, rejected = _profile_cases("routing_service_down", "dc_clos", "routeros")
    assert not cases
    assert {row["reason"] for row in rejected} == {"unsupported_device_profile"}
    cases, rejected = _profile_cases(
        "routing_service_down", "enterprise_branch", "iosxr"
    )
    assert "hq_edge" in {row["inject"]["host_name"] for row in cases}
    assert {row["inject"]["host_name"] for row in rejected} == {
        "isp1_core",
        "isp2_core",
    }
    # campus_lan converts its core: the OSPF binding fault also targets XR.
    cases, _ = _profile_cases("ospf_area_misconfiguration", "campus_lan", "iosxr")
    targets = {case["inject"]["host_name"] for case in cases}
    assert any(name.startswith("router_core") for name in targets)
    # A native implementation targets the XR routers, named as NIKA nodes.
    cases, _ = _profile_cases("bgp_asn_misconfig", "dc_clos", "iosxr")
    assert cases and all(case["device_profile"] == "iosxr" for case in cases)
    assert cases[0]["root_causes"] == [
        {
            "resource": {"kind": "node", "node": cases[0]["inject"]["host_name"]},
            "fault_type": "bgp_asn_misconfig",
        }
    ]
    cases, rejected = _profile_cases(
        "ospf_network_type_mismatch",
        "isp_abilene",
        "iosxr",
        igp="ospf",
        bgp_mode="none",
        rpki=False,
    )
    assert not cases
    assert {row["reason"] for row in rejected} == {"unsupported_device_profile"}


def test_native_rows_parse_and_need_licensed_images() -> None:
    link = {
        "scenario": "dc_clos",
        "failure": "link_down",
        "topo_size": "s",
        "inject": {"host_name": "leaf_router_0_0", "intf_name": "eth0"},
    }
    row = normalize_benchmark_row(dict(link, device_profile="routeros"))
    assert row["device_profile"] == "routeros"
    # dc_clos also runs on Kathara, so Containerlab rows keep the backend.
    row = normalize_benchmark_row(
        dict(link, backend="containerlab", device_profile="sonic")
    )
    assert (row["backend"], row["device_profile"]) == ("containerlab", "sonic")
    with pytest.raises(ValueError):
        normalize_benchmark_row(
            {
                **link,
                "scenario": "sdn_l3_clos",
                "device_profile": "iosxr",
                "inject": {"host_name": "h1", "intf_name": "eth0"},
            }
        )
    assert deployment_needs_licensed_images("dc_clos", "iosxr")
    assert not deployment_needs_licensed_images("dc_clos")
    assert deployment_needs_licensed_images("routeros_simple_bgp")


def test_bgp_md5_targets_originate_paths_in_route_reflector_plans() -> None:
    from nika.net_env.isp.bgp import compile_bgp_plan
    from nika.net_env.isp.igp import IspConfig, compile_isp_plan

    plan = compile_bgp_plan(
        compile_isp_plan(IspConfig(topology="abilene", igp="isis")), "ibgp_rr"
    )
    originators = {item.device for item in plan.originated}
    for profile in ("frr", "iosxr", "routeros"):
        cases, rejected = _profile_cases(
            "bgp_md5_password_mismatch",
            "isp_abilene",
            profile,
            igp="isis",
            bgp_mode="ibgp_rr",
            rpki=False,
        )
        assert {case["inject"]["host_name"] for case in cases} == originators
        assert all(row["inject"]["host_name"] not in originators for row in rejected)


def test_predicate_has_a_device_profile_dimension() -> None:
    link_down = get_failure_class("link_down")
    assert link_down.is_compatible("dc_clos", "iosxr")
    assert not link_down.is_compatible("sdn_l3_clos", "iosxr")
    assert link_down.runs_on_device_profile("iosxr")
    routing_down = get_failure_class("routing_service_down")
    # The mixed deployment retains FRR targets, but excludes native XR.
    assert routing_down.is_compatible("campus_lan", "iosxr")
    assert not routing_down.runs_on_device_profile("iosxr")
    # A Containerlab platform runs a failure through its provider (SONiC);
    # SR Linux needs the failure's declared Containerlab implementation.
    max_prefix = get_failure_class("bgp_max_prefix_exceeded")
    assert max_prefix.is_compatible("isp_abilene/ebgp", "sonic")
    assert not max_prefix.is_compatible("isp_abilene/ebgp", "nokia_srlinux")
    assert not max_prefix.is_compatible("isp_abilene/ebgp", backend="containerlab")
    assert max_prefix.is_compatible("isp_abilene/ebgp", backend="kathara")
    assert link_down.is_compatible("dc_clos", "sonic")
    # SONiC routers run FRR even where the scenario's default routers do not.
    assert routing_down.is_compatible("min3clos", "sonic")
    assert not routing_down.is_compatible("min3clos")
    assert not routing_down.is_compatible("iosxr_simple_bgp")
    assert not routing_down.is_compatible("routeros_simple_bgp")


@pytest.mark.parametrize(
    "failure", ["mtu_mismatch", "icmp_frag_needed_filter_misconfiguration"]
)
def test_pmtu_failures_run_where_routers_forward_in_linux(failure: str) -> None:
    cls = get_failure_class(failure)
    # SONiC forwards in the kernel on every ISP it deploys; SR Linux does not.
    assert cls.is_compatible("isp_dfn-bwin", "sonic")
    assert not cls.is_compatible("isp_dfn-bwin", "nokia_srlinux")
    assert not cls.is_compatible("isp_dfn-bwin", "frr")
    assert cls.is_compatible("isp_abilene", "frr")
    stacks = {
        (scenario, (options or {}).get("device_profile"))
        for _, scenario, _, options in iter_failure_case_specs(
            failure=failure, env="isp_dfn-bwin"
        )
    }
    assert stacks == {("isp_dfn-bwin", "sonic")}


def test_validation_results_round_trip_and_key_isp_as_one_environment(
    tmp_path,
) -> None:
    assert validation.cell_environment("isp_polska") == "isp"
    assert validation.cell_environment("dc_clos") == "dc_clos"
    path = tmp_path / "device_profiles.yaml"
    record = {
        "environment": "dc_clos",
        "device_profile": "iosxr",
        "failure": "bgp_asn_misconfig",
        "status": validation.VALIDATED,
        "recovery": "restored",
    }
    records = {"dc_clos/iosxr/bgp_asn_misconfig": record}
    validation.write_results(records, path)
    assert validation.load_results(path) == records
    assert validation.validated_cells(path) == records.keys()


def test_profile_validation_covers_containerlab_provider_platforms(
    tmp_path, monkeypatch
) -> None:
    import yaml

    from nika.workflows.benchmark import generate

    base = {
        "inject": {"host_name": "leaf1"},
        "root_causes": [
            {
                "resource": {"kind": "node", "node": "leaf1"},
                "fault_type": "bgp_asn_misconfig",
            }
        ],
    }
    cases = [base, {**base, "device_profile": "sonic"}]
    (tmp_path / "min3clos").mkdir()
    (tmp_path / "min3clos" / "bgp_asn_misconfig.yaml").write_text(
        yaml.safe_dump(
            {
                "scenario": {"name": "min3clos"},
                "failure": {"fault_type": "bgp_asn_misconfig", "cases": cases},
            }
        )
    )
    cells = validation.declared_cells(tmp_path)
    assert [(c.key, c.native_target) for c in cells] == [
        ("min3clos/sonic/bgp_asn_misconfig", True)
    ]
    assert cells[0].row["device_profile"] == "sonic"
    assert validation.profile_image("sonic") == "docker-sonic-vs:202505-1238524"

    # --validated-only drops SONiC rows of unvalidated cells, keeps SR Linux.
    monkeypatch.setattr(validation, "validated_cells", lambda: set())
    monkeypatch.setattr(
        generate,
        "iter_failure_case_specs",
        lambda: iter(
            [
                ("bgp_asn_misconfig", "min3clos", "", None),
                ("bgp_asn_misconfig", "min3clos", "", {"device_profile": "sonic"}),
            ]
        ),
    )
    build = Mock(return_value=([], []))
    monkeypatch.setattr(generate, "build_failure_cases", build)
    generate.build_candidate_catalog(validated_only=True)
    assert [call.kwargs["isp_options"] for call in build.call_args_list] == [None]


def test_runs_select_rows_by_platform_and_name_missing_licensed_images(
    monkeypatch,
) -> None:
    from nika.net_env.utils.kathara.docker_files import docker_images
    from nika.workflows.benchmark.licensed import (
        require_licensed_images,
        select_rows,
    )

    native = {"scenario": "dc_clos", "device_profile": "routeros"}
    licensed = {"scenario": "routeros_simple_bgp"}
    frr = {"scenario": "dc_clos"}
    rows = [native, licensed, frr]
    assert select_rows(rows, skip_licensed=True) == [frr]
    assert select_rows(rows, device_profiles=["routeros"]) == [native, licensed]
    assert select_rows(rows, device_profiles=["frr"]) == [frr]
    srl = {"scenario": "min3clos"}
    sonic = {"scenario": "min3clos", "device_profile": "sonic"}
    isp_srl = {"scenario": "isp_pdh", "backend": "containerlab"}
    platform_rows = [srl, sonic, isp_srl, frr]
    assert select_rows(platform_rows, device_profiles=["sonic"]) == [sonic]
    assert select_rows(platform_rows, device_profiles=["nokia_srlinux"]) == [
        srl,
        isp_srl,
    ]
    monkeypatch.setattr(docker_images, "image_exists", lambda image: False)
    with pytest.raises(ValueError, match="--skip-licensed") as exc:
        require_licensed_images(rows)
    assert "dc_clos/routeros x1" in str(exc.value)
    assert "routeros_simple_bgp/routeros x1" in str(exc.value)
    require_licensed_images([frr])


@pytest.mark.parametrize("profile", ["iosxr", "routeros"])
@pytest.mark.parametrize("method", ["inject_fault", "verify_fault"])
def test_generic_guard_refuses_native_targets_before_running_commands(profile, method):
    from types import SimpleNamespace

    from nika.failures.base import Failure
    from nika.runtime.base import RuntimeCapabilityError

    class FrrOnlyFailure(Failure):
        def inject_fault(self, params):
            return "executed"

        def verify_fault(self, params):
            return "executed"

    failure = object.__new__(FrrOnlyFailure)
    failure.net_env = SimpleNamespace(
        machine_identities={
            "native": SimpleNamespace(capabilities=(profile,)),
            "frr": SimpleNamespace(capabilities=("frr",)),
        }
    )
    with pytest.raises(RuntimeCapabilityError, match="native routers"):
        getattr(failure, method)(params={"host_name": "native"})
    assert getattr(failure, method)({"host_name": "frr"}) == "executed"


def test_profile_validation_resumes_and_preserves_other_writers(tmp_path, monkeypatch):
    import fcntl
    from contextlib import contextmanager

    from nika.net_env.utils.kathara.docker_files import docker_images
    from nika.task_identity import task_id_for_row

    path = tmp_path / "results.yaml"
    lock_path = tmp_path / "lab.lock"
    row = {
        "scenario": "dc_clos",
        "failure": "link_down",
        "device_profile": "routeros",
        "inject": {"host_name": "r1", "intf_name": "eth0"},
    }
    cell = validation.Cell("dc_clos", "routeros", "link_down", row, True)
    calls = []

    def run_cell(current, **kwargs):
        with lock_path.open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls.append(current)
        return {
            "environment": current.environment,
            "device_profile": current.device_profile,
            "failure": current.failure,
            "task_id": task_id_for_row(current.row),
            "status": "validated",
            "recovery": "restored",
            "duration_sec": 1,
        }

    original_lock = validation.heavy_lab_lock

    @contextmanager
    def competing_writer():
        # Simulate a validator completing another cell before we acquire the lock.
        with original_lock(lock_path):
            records = validation.load_results(path)
            records["dc_clos/iosxr/link_down"] = {
                "environment": "dc_clos",
                "device_profile": "iosxr",
                "failure": "link_down",
                "status": "validated",
            }
            validation.write_results(records, path)
            yield

    monkeypatch.setattr(validation, "heavy_lab_lock", competing_writer)
    monkeypatch.setattr(validation, "run_cell", run_cell)
    monkeypatch.setattr(docker_images, "image_exists", lambda image: True)
    validation.validate_cells([cell], results_path=path, echo=lambda message: None)
    validation.validate_cells([cell], results_path=path, echo=lambda message: None)
    assert len(calls) == 1
    assert "dc_clos/iosxr/link_down" in validation.load_results(path)
    changed = validation.Cell(
        cell.environment,
        cell.device_profile,
        cell.failure,
        {**row, "inject": {"host_name": "r2", "intf_name": "eth0"}},
        True,
    )
    validation.validate_cells([changed], results_path=path, echo=lambda message: None)
    assert len(calls) == 2


def test_hijack_compatibility_covers_supported_backends() -> None:
    # ISP hijacking supports FRR, SONiC, and SR Linux router operations.
    hijack = get_failure_class("bgp_hijacking")
    assert hijack.is_compatible("enterprise_branch")
    assert not hijack.is_compatible("min3clos")
    assert hijack.is_compatible("isp_abilene", "sonic", backend="containerlab")
    # Multi-backend scenarios retain a usable Kathara deployment.
    assert hijack.is_compatible("isp_abilene")
    assert hijack.is_compatible("isp_abilene", backend="kathara")
    assert hijack.is_compatible("isp_abilene", backend="containerlab")
    assert hijack.is_compatible("isp_abilene", "nokia_srlinux", backend="containerlab")
    assert not list(iter_failure_case_specs(failure="bgp_hijacking", env="min3clos"))
    # A link failure applied outside the nodes runs on both backends.
    corruption = get_failure_class("link_packet_corruption")
    assert corruption.is_compatible("min3clos", "sonic", backend="containerlab")
    assert corruption.is_compatible("isp_abilene", backend="containerlab")


def test_forwarding_corruption_runs_on_containerlab_wire_ends() -> None:
    corruption = get_failure_class("device_forwarding_packet_corruption")
    # The classifier sits on the host-side wire end, so any Containerlab
    # router platform carries it.
    assert corruption.is_compatible("min3clos", "nokia_srlinux")
    assert corruption.is_compatible("min3clos", "sonic")
    assert corruption.runs_on_device_profile("sonic")
    # RouterOS transit packets cross the classifier; XRd marks them as local.
    assert not corruption.runs_on_device_profile("iosxr")
    assert corruption.runs_on_device_profile("routeros")


def test_routeros_pairs_accept_host_side_link_faults() -> None:
    from nika.workflows.benchmark.inject_resolve import validate_benchmark_case

    profile = {"device_profile": "routeros"}
    cases, _ = build_failure_cases(
        failure="link_flap", scenario="dc_clos", topo_size="s", deploy_options=profile
    )
    fabric_port = {"host_name": "leaf_1", "intf_name": "eth3"}
    pair = next(
        case["inject"]
        for case in cases
        if fabric_port.items() <= case["inject"].items()
    )
    problem = get_failure_class("link_flap")(
        "dc_clos", topo_size="s", device_profile="routeros", offline=True
    )
    assert problem.resolve_params(fabric_port).up_time == int(pair["up_time"]) == 3
    assert problem.resolve_params(fabric_port, up_time=1).up_time == 1
    assert (
        problem.resolve_params({"host_name": "leaf_1", "intf_name": "eth0"}).up_time
        == 1
    )
    # The opposite port on this same link carries both egress classifiers.
    for failure in ("device_forwarding_packet_corruption", "device_flow_blackhole"):
        validate_benchmark_case(
            "dc_clos",
            failure,
            {"forwarding_device": "spine_1", "intf_name": "eth0", "seed": "42"},
            "s",
            deploy_options=profile,
        )


def test_containerlab_isp_size_follows_platform_memory() -> None:
    from nika.net_env.isp.capacity import containerlab_isp_supported

    # SR Linux keeps graphs of up to 11 routers; SONiC routers need less memory.
    assert containerlab_isp_supported("isp_pdh", "nokia_srlinux")
    assert not containerlab_isp_supported("isp_abilene", "nokia_srlinux")
    assert containerlab_isp_supported("isp_abilene", "sonic")
    assert containerlab_isp_supported("isp_geant", "sonic")
    assert not containerlab_isp_supported("isp_brain", "sonic")
    platforms = {
        (options["backend"], options["device_profile"])
        for _, _, _, options in iter_failure_case_specs(
            env="isp_geant", failure="bgp_max_prefix_exceeded"
        )
    }
    assert ("containerlab", "sonic") in platforms
    assert all(profile != "nokia_srlinux" for _, profile in platforms)


def test_compatibility_obeys_declared_path_bdp_ceiling() -> None:
    from nika.failures.base import Failure
    from nika.net_env.net_env_pool import scenario_path_bdp_limit_bytes

    class NeedsLargeBdp(Failure):
        minimum_path_bdp_bytes = 65536

    assert scenario_path_bdp_limit_bytes("enterprise_branch", "routeros") == 10000
    assert not get_failure_class("tcp_receive_window_limited").is_compatible(
        "enterprise_branch", "routeros"
    )
    assert not NeedsLargeBdp.is_compatible("enterprise_branch", "routeros")
    assert NeedsLargeBdp.is_compatible("enterprise_branch", "frr")
    assert NeedsLargeBdp.is_compatible("enterprise_branch", "iosxr")
    assert NeedsLargeBdp.is_compatible("enterprise_branch")
    assert scenario_path_bdp_limit_bytes("dc_clos", "routeros") is None
    NeedsLargeBdp.minimum_path_bdp_bytes = 10000
    assert NeedsLargeBdp.is_compatible("enterprise_branch", "routeros")


def test_containerlab_catalog_task_id_round_trip() -> None:
    from nika.config import BENCHMARK_POOL_DIR
    from nika.task_identity import task_id_for_row
    from nika.workflows.case import load_example_cases

    catalog = BENCHMARK_POOL_DIR / "min3clos" / "host_static_blackhole.yaml"
    rows = load_example_cases(catalog)
    assert rows
    row = rows[0]
    assert load_example_cases(catalog, task_id=task_id_for_row(row)) == [row]


def test_compatibility_obeys_declared_path_rate() -> None:
    receiver = get_failure_class("receiver_resource_contention")
    sender = get_failure_class("sender_resource_contention")
    # Every RouterOS path is slower than a CPU-starved reader.
    assert not receiver.is_compatible("dc_clos", "routeros")
    assert receiver.is_compatible("dc_clos", "iosxr")
    # The 1 Mbit/s RouterOS fabric keeps a quota-held sender's effect; the
    # enterprise overlay shrinks best effort below it.
    assert sender.is_compatible("dc_clos", "routeros")
    assert not sender.is_compatible("enterprise_branch", "routeros")
    # TCP sustains about 1 Mbit/s even under heavy corruption.
    assert not get_failure_class("link_packet_corruption").is_compatible(
        "dc_clos", "routeros"
    )


def test_cases_without_a_reference_diagnosis_are_rejected():
    cases, rejected = _profile_cases(
        "bgp_acl_block", "dc_clos", "sonic", backend="containerlab"
    )
    assert not cases
    assert {row["reason"] for row in rejected} == {"no_reference_diagnosis"}
    # A switch-to-switch link has no receiver that counts corrupted frames.
    cases, rejected = build_failure_cases(
        failure="link_packet_corruption",
        scenario="p4_dc_fabric",
        topo_size="s",
        isp_options=None,
    )
    assert cases
    assert {row["reason"] for row in rejected} == {"no_reference_diagnosis"}


def test_advertisement_faults_need_a_network_statement_to_withdraw():
    cases, rejected = build_failure_cases(
        failure="bgp_missing_route_advertisement",
        scenario="routeros_simple_bgp",
        topo_size="",
        isp_options=None,
    )
    assert not cases
    assert "network statement" in rejected[0]["error"]


def test_every_environment_baseline_profile_parses() -> None:
    from nika.net_env.net_env_pool import list_all_net_envs, scenario_baseline_traffic
    from nika.traffic.profiles import normalize_traffic

    for scenario in list_all_net_envs():
        assert normalize_traffic(scenario_baseline_traffic(scenario)), scenario


def test_faulty_and_healthy_cases_run_the_same_baseline() -> None:
    from nika.workflows.benchmark.generate import _healthy_specs

    baseline = {"pattern": "uniform", "load_mbps": 1.0}
    documents = []
    for failure in ("link_down", "link_flap"):
        cases, _ = build_failure_cases(
            failure=failure, scenario="dc_clos", topo_size="s", isp_options=None
        )
        assert cases and all(case["traffic"] == baseline for case in cases)
        documents.append(
            {
                "scenario": {"name": "dc_clos"},
                "failure": {"fault_type": failure, "cases": cases},
            }
        )
    specs = [spec for spec in _healthy_specs(documents) if spec[0] == "dc_clos"]
    assert specs and all(options["traffic"] == baseline for _, _, options in specs)


def test_public_service_link_is_observed_from_a_guest_host() -> None:
    cases, _ = build_failure_cases(
        failure="link_packet_corruption",
        scenario="enterprise_branch",
        topo_size="s",
        isp_options=None,
    )
    row = next(c for c in cases if c["inject"]["host_name"] == "internet_web")
    assert row["inject"]["observer_device"].endswith("_guest_pc")
    assert row["inject"]["probe_dst_ip"] == "198.51.100.10"


@pytest.mark.parametrize("profile", ["iosxr", "routeros"])
def test_duplicate_ospf_id_targets_have_stub_subnets(profile):
    cases, rejected = _profile_cases("ospf_duplicate_router_id", "campus_lan", profile)
    assert {case["inject"]["host_name"] for case in cases} == {
        "router_dist_1_1",
        "router_dist_2_1",
        "server_access_router",
    }
    assert {row["inject"]["host_name"] for row in rejected} == {
        "router_core_1",
        "router_core_2",
        "router_core_3",
    }
    cases, rejected = _profile_cases(
        "ospf_duplicate_router_id",
        "isp_abilene",
        profile,
        igp="ospf",
        bgp_mode="ebgp",
        rpki=False,
    )
    assert cases and not rejected
    assert failure_supports_profile(
        get_failure_class("ospf_duplicate_router_id"), profile
    )


def test_bgp_ttl_security_requires_a_reproducible_native_mismatch():
    failure = get_failure_class("bgp_ttl_security_mismatch")
    assert failure_supports_profile(failure, "iosxr")
    assert not failure_supports_profile(failure, "routeros")
    for profile in ("iosxr", "routeros"):
        cases, rejected = _profile_cases(
            "bgp_ttl_security_mismatch", "dc_clos", profile
        )
        if profile == "iosxr":
            assert cases and not rejected
        else:
            assert not cases
            assert {row["reason"] for row in rejected} == {"unsupported_device_profile"}


@pytest.mark.parametrize("profile", ["frr", "iosxr", "routeros"])
def test_ospf_timer_mismatch_requires_a_host_serving_cut_edge(profile):
    from types import SimpleNamespace

    from nika.failures.rca.materialize import ground_truth_for_case
    from nika.failures.support.ospf_topology import ospf_router_links
    from nika.net_env.net_env_pool import get_net_env_instance

    failure = get_failure_class("ospf_hello_interval_mismatch")
    env = get_net_env_instance("campus_lan", topo_size="s", device_profile=profile)
    ctx = SimpleNamespace(net_env=env, scenario="campus_lan", topo_size="s")
    valid = {"host_name": "router_core_1", "intf_name": "eth2"}
    failure.validate_benchmark_inject(ctx, valid)
    truth = ground_truth_for_case(
        failure=failure.root_cause_name,
        params=valid,
        scenario="campus_lan",
        topo_size="s",
        net_env=env,
    )
    assert [cause.resource.id for cause in truth.root_causes] == [
        "interface/router_core_1/eth2",
        "interface/router_dist_1_1/eth0",
    ]
    if profile != "frr":
        assert failure_supports_profile(failure, profile)
    for ends in ospf_router_links(env):
        if all(node.startswith("router_core_") for node, _ in ends):
            host, intf = ends[0]
            with pytest.raises(ValueError, match="cut edge serving hosts"):
                failure.validate_benchmark_inject(
                    ctx, {"host_name": host, "intf_name": intf}
                )
            break
    else:
        pytest.fail("campus topology has no redundant core link")


def test_ospf_timer_mismatch_reports_an_environment_without_a_cut_edge():
    from nika.workflows.benchmark.inject_resolve import resolve_inject_params

    routing = {"igp": "ospf", "bgp_mode": "none", "rpki": False}
    failure = "ospf_hello_interval_mismatch"
    with pytest.raises(ValueError, match="cut edge serving hosts"):
        resolve_inject_params(failure, "isp_france", "s", isp_options=routing)
    cases, rejected = build_failure_cases(
        failure=failure,
        scenario="isp_france",
        topo_size="s",
        isp_options=routing,
    )
    assert not cases
    assert {row["reason"] for row in rejected} == {"case_validation_failed"}
    assert all("cut edge serving hosts" in row["error"] for row in rejected)
    assert all(row["inject"] == {} for row in rejected)


@pytest.mark.parametrize("receipt", [None, "not_defined"])
def test_cached_validation_requires_a_recovery_receipt(tmp_path, monkeypatch, receipt):
    from contextlib import nullcontext

    from nika.net_env.utils.kathara.docker_files import docker_images
    from nika.task_identity import task_id_for_row

    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "device_profile": "routeros",
        "failure": "bgp_asn_misconfig",
        "inject": {"host_name": "leaf_router_0_0"},
    }
    cell = validation.Cell("dc_clos", "routeros", row["failure"], row, True)
    previous = {
        "environment": cell.environment,
        "device_profile": cell.device_profile,
        "failure": cell.failure,
        "task_id": task_id_for_row(row),
        "status": validation.VALIDATED,
    }
    if receipt is not None:
        previous["recovery"] = receipt
    path = tmp_path / "validation.yaml"
    validation.write_results({cell.key: previous}, path)
    assert validation.validated_cells(path) == set()
    run = Mock(return_value={**previous, "recovery": "restored", "duration_sec": 0})
    monkeypatch.setattr(validation, "run_cell", run)
    monkeypatch.setattr(validation, "heavy_lab_lock", nullcontext)
    monkeypatch.setattr(validation, "profile_image", lambda profile: "test-image")
    monkeypatch.setattr(docker_images, "image_exists", lambda image: True)
    for _ in range(2):
        validation.validate_cells([cell], results_path=path, echo=lambda message: None)
    run.assert_called_once_with(cell, result_dir=None)
    assert validation.validated_cells(path) == {cell.key}
