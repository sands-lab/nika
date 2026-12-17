"""Ordered failure cases shared by PR selection and nightly execution."""

from __future__ import annotations

from dataclasses import dataclass, field

from nika.platforms import native_kathara_profiles, platform_image

VENDOR_IMAGES = {
    profile: platform_image(profile) for profile in sorted(native_kathara_profiles())
}


@dataclass(frozen=True)
class FailureE2ECase:
    failure: str
    scenario: str
    env_run_args: tuple[str, ...] = ()
    topo_size: str = "s"
    inject_params: dict[str, str] | None = None
    inject_seed: int = 1
    deploy_options: dict[str, str | bool] | None = None
    checks: frozenset[str] = frozenset({"verify", "symptom", "recover"})
    param_overrides: dict[str, str] = field(default_factory=dict)
    sleep_after_inject_sec: float = 0.0

    @property
    def licensed_profile(self) -> str | None:
        args = self.env_run_args
        profile = (
            args[args.index("--device-profile") + 1]
            if "--device-profile" in args
            else self.scenario.removesuffix("_simple_bgp")
        )
        return profile if profile in VENDOR_IMAGES else None

    @property
    def needs_clab(self) -> bool:
        return self.scenario == "min3clos" or "containerlab" in self.env_run_args


FAILURE_CASES = (
    *(
        FailureE2ECase(
            failure="rib_fib_inconsistency",
            scenario=scenario,
            env_run_args=("-s", "s"),
            inject_params={"host_name": host},
            sleep_after_inject_sec=30,
        )
        for scenario, host in (
            ("dc_clos", "leaf_1"),
            ("campus_lan", "router_dist_1_1"),
        )
    ),
    *(
        FailureE2ECase(
            failure="rib_fib_inconsistency",
            scenario="isp_abilene",
            env_run_args=("--igp", igp, "--bgp-mode", mode),
            deploy_options={"igp": igp, "bgp_mode": mode, "rpki": False},
            inject_seed=seed,
            sleep_after_inject_sec=30,
        )
        for seed, igp, mode in (
            (1, "isis", "none"),
            (2, "ospf", "none"),
            (3, "isis", "ibgp_rr"),
            (4, "ospf", "ebgp"),
        )
    ),
    *(
        FailureE2ECase(
            failure="rib_fib_inconsistency",
            scenario=scenario,
            sleep_after_inject_sec=30,
        )
        for scenario in (
            "isp_abilene_ebgp_rpki",
            "isp_abilene_ebgp_rtbh",
        )
    ),
    *(
        FailureE2ECase(
            failure="ospf_acl_block",
            scenario=scenario,
            env_run_args=(
                (("-s", "s") if scenario == "campus_lan" else ("--igp", "ospf"))
                + (("--device-profile", profile) if profile != "frr" else ())
            ),
            deploy_options=(
                {
                    "igp": "ospf",
                    "bgp_mode": "none",
                    "rpki": False,
                    "device_profile": profile,
                }
                if scenario == "isp_abilene"
                else None
            ),
            inject_params={
                "host_name": "router_core_1" if scenario == "campus_lan" else "sttlng"
            },
        )
        for scenario in ("campus_lan", "isp_abilene")
        for profile in ("frr", "iosxr", "routeros")
    ),
    *(
        FailureE2ECase(
            failure="vrf_route_target_mismatch",
            scenario="enterprise_branch",
            env_run_args=("-s", "s")
            + (("--device-profile", profile) if profile == "routeros" else ()),
            inject_params={"host_name": host, "vrf_name": vrf},
            inject_seed=seed,
        )
        for profile in ("frr", "routeros")
        for host, vrf, seed in (
            ("br1_edge", "vrf_corp", 1),
            ("hq_edge", "vrf_server", 2),
        )
    ),
    FailureE2ECase(
        failure="vrf_route_target_mismatch",
        scenario="enterprise_branch",
        env_run_args=("-s", "s", "--device-profile", "iosxr"),
        inject_params={"host_name": "br1_edge"},
    ),
    *(
        FailureE2ECase(
            failure="overlay_qos_ef_undersized",
            scenario="enterprise_branch",
            topo_size=size,
            env_run_args=("-s", size)
            + (("--device-profile", profile) if profile == "routeros" else ()),
        )
        for profile in ("frr", "routeros")
        for size in (("s",) if profile == "routeros" else ("s", "m", "l"))
    ),
    *(
        FailureE2ECase(
            failure="ospf_stub_area_mismatch",
            scenario="campus_lan",
            env_run_args=("-s", "s")
            + (("--device-profile", profile) if profile != "frr" else ()),
            inject_params=(
                {"host_name": "router_core_1", "intf_name": "eth2"}
                if profile == "iosxr"
                else {"host_name": "router_dist_1_1", "intf_name": "eth0"}
            ),
        )
        for profile in ("frr", "iosxr", "routeros")
    ),
    *(
        FailureE2ECase(
            failure="bgp_address_family_not_activated",
            scenario=scenario,
            env_run_args=("-s", "s", "--device-profile", "routeros"),
            inject_params={"host_name": host},
        )
        for scenario, host in (
            ("dc_clos", "leaf_1"),
            ("enterprise_branch", "br1_edge"),
        )
    ),
    *(
        FailureE2ECase(
            failure="bgp_address_family_not_activated",
            scenario="isp_abilene",
            env_run_args=(
                "--igp",
                "isis" if mode == "ibgp_rr" else "ospf",
                "--bgp-mode",
                mode,
                "--device-profile",
                "routeros",
            ),
            deploy_options={
                "igp": "isis" if mode == "ibgp_rr" else "ospf",
                "bgp_mode": mode,
                "rpki": False,
            },
            inject_params={"host_name": "sttlng" if mode == "ibgp_rr" else "atlang"},
            inject_seed=0 if mode == "ebgp" else 1,
        )
        for mode in ("ebgp", "ibgp_rr")
    ),
    *(
        FailureE2ECase(
            failure="ospf_hello_interval_mismatch",
            scenario=scenario,
            env_run_args=(
                (("-s", "s") if scenario == "campus_lan" else ("--igp", "ospf"))
                + (("--device-profile", profile) if profile != "frr" else ())
            ),
            deploy_options=(
                {
                    "igp": "ospf",
                    "bgp_mode": "none",
                    "rpki": False,
                    "device_profile": profile,
                }
                if scenario == "isp_abilene"
                else None
            ),
            inject_params=(
                {"host_name": "router_core_1", "intf_name": "eth2"}
                if scenario == "campus_lan"
                else None
            ),
        )
        for scenario in ("campus_lan", "isp_abilene")
        for profile in ("frr", "iosxr", "routeros")
    ),
    FailureE2ECase(
        failure="bgp_max_prefix_exceeded",
        scenario="isp_abilene",
        env_run_args=("--igp", "ospf", "--bgp-mode", "ebgp"),
        deploy_options={"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
    ),
    FailureE2ECase(
        failure="ospf_neighbor_missing",
        scenario="campus_lan",
        env_run_args=("-s", "s"),
        inject_params={"host_name": "router_core_1"},
    ),
    FailureE2ECase(
        failure="ospf_neighbor_missing",
        scenario="isp_abilene",
        env_run_args=("--igp", "ospf"),
        deploy_options={"igp": "ospf", "bgp_mode": "none", "rpki": False},
    ),
    *(
        FailureE2ECase(
            failure="bgp_max_prefix_exceeded",
            scenario=scenario,
            env_run_args=(
                "--igp",
                "ospf",
                "--bgp-mode",
                "ebgp",
                "--device-profile",
                profile,
            ),
            deploy_options={
                "igp": "ospf",
                "bgp_mode": "ebgp",
                "rpki": False,
                "device_profile": profile,
            },
        )
        for scenario in ("isp_abilene", "isp_geant")
        for profile in ("iosxr", "routeros")
    ),
    *(
        FailureE2ECase(
            failure="ospf_neighbor_missing",
            scenario="campus_lan",
            env_run_args=("-s", "s", "--device-profile", profile),
            inject_params={"host_name": "router_core_1"},
        )
        for profile in ("iosxr", "routeros")
    ),
    *(
        FailureE2ECase(
            failure="ospf_neighbor_missing",
            scenario="isp_abilene",
            env_run_args=("--igp", "ospf", "--device-profile", profile),
            deploy_options={
                "igp": "ospf",
                "bgp_mode": "none",
                "rpki": False,
                "device_profile": profile,
            },
        )
        for profile in ("iosxr", "routeros")
    ),
    FailureE2ECase(
        failure="bgp_hijacking",
        scenario="simple_bgp",
        inject_params={
            "host_name": "router2",
            "target_network": "200.1.1.0/25",
            "symptom_host": "router1",
            "observer_host": "pc1",
            "probe_dst_ip": "200.1.1.3",
        },
    ),
    FailureE2ECase(
        failure="receiver_resource_contention",
        scenario="dc_clos",
        env_run_args=("-s", "s"),
        param_overrides={"duration": "1"},
        sleep_after_inject_sec=3.0,
    ),
    FailureE2ECase(
        failure="tcp_syn_flood_attack",
        scenario="p4_dc_gateway",
        env_run_args=("-s", "s"),
        param_overrides={"duration": "1"},
        sleep_after_inject_sec=3.0,
    ),
    FailureE2ECase("link_down", "dc_clos", ("-s", "s")),
    FailureE2ECase("link_capacity_bottleneck", "dc_clos", ("-s", "s")),
    FailureE2ECase("load_balancer_overload", "campus_lan", ("-s", "s")),
    FailureE2ECase("tls_certificate_expired", "campus_lan", ("-s", "s")),
    FailureE2ECase("sender_resource_contention", "dc_clos", ("-s", "s")),
    FailureE2ECase(
        failure="tcp_receive_window_limited",
        scenario="enterprise_branch",
        env_run_args=("-s", "m"),
        topo_size="m",
        param_overrides={"baseline_trials": "1", "iperf_duration_sec": "3"},
    ),
    FailureE2ECase("device_flow_blackhole", "dc_clos", ("-s", "s")),
    FailureE2ECase(
        failure="device_flow_blackhole",
        scenario="dc_clos",
        env_run_args=("-s", "s", "--device-profile", "routeros"),
    ),
    FailureE2ECase("bgp_ttl_security_mismatch", "dc_clos", ("-s", "s")),
    *[
        FailureE2ECase(
            failure="ospf_area_range_suppression",
            scenario="campus_lan",
            topo_size=size,
            env_run_args=(
                "-s",
                size,
                *(("--device-profile", profile) if profile else ()),
            ),
            inject_params={"host_name": host, "area": "0.0.0.1"},
            inject_seed=1 if host == "router_core_1" else 2,
        )
        for profile, size, host in (
            (None, "s", "router_core_1"),
            (None, "s", "router_core_2"),
            ("iosxr", "s", "router_core_1"),
            ("routeros", "s", "router_core_2"),
        )
    ],
    *(
        FailureE2ECase(
            failure="bgp_md5_password_mismatch",
            scenario=scenario,
            env_run_args=("-s", "s", *profile_args),
            inject_params={"host_name": host},
        )
        for scenario, host in (
            ("dc_clos", "leaf_1"),
            ("enterprise_branch", "br1_edge"),
        )
        for profile_args in (
            (),
            ("--device-profile", "iosxr"),
            ("--device-profile", "routeros"),
        )
    ),
    *(
        FailureE2ECase(
            failure="bgp_md5_password_mismatch",
            scenario="isp_abilene",
            env_run_args=(
                "--igp",
                "isis" if mode == "ibgp_rr" else "ospf",
                "--bgp-mode",
                mode,
                *profile_args,
            ),
            deploy_options={
                "igp": "isis" if mode == "ibgp_rr" else "ospf",
                "bgp_mode": mode,
                "rpki": False,
            },
            inject_params=(
                {"host_name": "atlang", "neighbor_ip": "10.0.0.5"}
                if mode == "ebgp"
                else {"host_name": "sttlng"}
            ),
            inject_seed=0 if mode == "ebgp" else 1,
        )
        for mode in ("ebgp", "ibgp_rr")
        for profile_args in (
            (),
            ("--device-profile", "iosxr"),
            ("--device-profile", "routeros"),
        )
    ),
    *(
        FailureE2ECase(
            failure="bgp_md5_password_mismatch",
            scenario=scenario,
            topo_size="",
            inject_params={"host_name": "router1"},
        )
        for scenario in ("iosxr_simple_bgp", "routeros_simple_bgp")
    ),
    # The adjacent-neighbor branch (campus_lan area 1) and the LSA-shadowing
    # branch (single-area ISP).
    FailureE2ECase("ospf_duplicate_router_id", "campus_lan", ("-s", "s")),
    FailureE2ECase(
        failure="ospf_duplicate_router_id",
        scenario="isp_abilene",
        env_run_args=("--igp", "ospf", "--bgp-mode", "ebgp"),
        deploy_options={"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
    ),
    FailureE2ECase("ospf_network_type_mismatch", "campus_lan", ("-s", "s")),
    FailureE2ECase(
        failure="ospf_network_type_mismatch",
        scenario="isp_abilene",
        env_run_args=("--igp", "ospf"),
        deploy_options={"igp": "ospf", "bgp_mode": "none", "rpki": False},
    ),
    FailureE2ECase(
        failure="ospf_network_type_mismatch",
        scenario="isp_abilene",
        env_run_args=("--igp", "ospf", "--device-profile", "routeros"),
        deploy_options={
            "igp": "ospf",
            "bgp_mode": "none",
            "rpki": False,
            "device_profile": "routeros",
        },
        inject_params={"host_name": "atlang", "intf_name": "eth1"},
    ),
    FailureE2ECase(
        failure="ospf_network_type_mismatch",
        scenario="campus_lan",
        env_run_args=("-s", "s", "--device-profile", "routeros"),
        inject_params={"host_name": "router_core_1", "intf_name": "eth2"},
    ),
    FailureE2ECase("switch_datapath_id_conflict", "sdn_l3_clos", ("-s", "s")),
    FailureE2ECase(
        failure="k8s_service_target_port_mismatch",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_service_target_port_mismatch",
        scenario="llmd_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_service_selector_mismatch",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_service_selector_mismatch",
        scenario="llmd_lab",
        topo_size="",
    ),
    *(
        FailureE2ECase(
            failure="k8s_vxlan_neighbor_stale",
            scenario=scenario,
            topo_size="",
        )
        for scenario in ("k8s_lab", "llmd_lab")
    ),
    FailureE2ECase(
        failure="k8s_ingress_rate_limit_misconfig",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_ingress_class_mismatch",
        scenario="k8s_lab",
        topo_size="",
    ),
    *(
        FailureE2ECase(
            failure="k8s_coredns_forward_loop",
            scenario=scenario,
            topo_size="",
        )
        for scenario in ("k8s_lab", "llmd_lab")
    ),
    *(
        FailureE2ECase(
            failure="k8s_readiness_probe_misconfig",
            scenario=scenario,
            topo_size="",
        )
        for scenario in ("k8s_lab", "llmd_lab")
    ),
    FailureE2ECase(
        failure="k8s_deployment_replicas_zero",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_deployment_replicas_zero",
        scenario="llmd_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="k8s_node_noexecute_taint",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="lb_advertisement_missing",
        scenario="k8s_lab",
        topo_size="",
    ),
    FailureE2ECase(
        failure="ospf_duplicate_router_id",
        scenario="campus_lan",
        env_run_args=("-s", "s", "--device-profile", "routeros"),
        inject_params={"host_name": "router_dist_1_1"},
    ),
    FailureE2ECase(
        failure="ospf_duplicate_router_id",
        scenario="isp_abilene",
        env_run_args=(
            "--igp",
            "ospf",
            "--bgp-mode",
            "ebgp",
            "--device-profile",
            "iosxr",
        ),
        deploy_options={"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
        inject_params={"host_name": "chinng"},
    ),
    FailureE2ECase(
        failure="bgp_ttl_security_mismatch",
        scenario="iosxr_simple_bgp",
        topo_size="",
        inject_params={"host_name": "router1"},
        sleep_after_inject_sec=30.0,
    ),
    FailureE2ECase(
        failure="bgp_ttl_security_mismatch",
        scenario="dc_clos",
        env_run_args=("-s", "s", "--device-profile", "iosxr"),
        inject_params={"host_name": "leaf_1"},
        sleep_after_inject_sec=30.0,
    ),
    FailureE2ECase(
        failure="lb_advertisement_missing",
        scenario="llmd_lab",
        topo_size="",
    ),
    # Native routers only: IOS XR's RFC 8212 default and RouterOS's
    # undefined filter chain.
    *(
        FailureE2ECase(
            failure="bgp_session_policy_missing",
            scenario="dc_clos",
            env_run_args=("-s", "s", "--device-profile", profile),
            inject_params={"host_name": "leaf_2"},
        )
        for profile in ("iosxr", "routeros")
    ),
    *(
        FailureE2ECase(
            failure="bgp_prefix_list_length_mismatch",
            scenario="enterprise_branch",
            env_run_args=("-s", "s")
            + (("--device-profile", profile) if profile != "frr" else ()),
            inject_params={"host_name": "br1_edge"},
        )
        for profile in ("frr", "routeros", "iosxr")
    ),
    FailureE2ECase(
        failure="bgp_session_policy_missing",
        scenario="enterprise_branch",
        env_run_args=("-s", "s", "--device-profile", "routeros"),
        inject_params={"host_name": "br1_edge"},
    ),
    FailureE2ECase(
        failure="isis_metric_style_mismatch",
        scenario="isp_abilene",
        env_run_args=("--igp", "isis"),
        deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
    ),
    *(
        FailureE2ECase(
            failure="isis_metric_style_mismatch",
            scenario="isp_arpanet196912",
            env_run_args=("--igp", "isis", "--device-profile", profile),
            deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
        )
        for profile in ("iosxr", "routeros")
    ),
    FailureE2ECase(
        failure="isis_circuit_level_mismatch",
        scenario="isp_abilene",
        env_run_args=("--igp", "isis"),
        deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
    ),
    *(
        FailureE2ECase(
            failure="isis_circuit_level_mismatch",
            scenario="isp_arpanet196912",
            env_run_args=("--igp", "isis", "--device-profile", profile),
            deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
        )
        for profile in ("iosxr", "routeros")
    ),
    FailureE2ECase(
        failure="isis_authentication_mismatch",
        scenario="isp_abilene",
        env_run_args=("--igp", "isis"),
        deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
    ),
    FailureE2ECase(
        failure="isis_authentication_mismatch",
        scenario="isp_arpanet196912",
        env_run_args=("--igp", "isis", "--device-profile", "iosxr"),
        deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
    ),
    FailureE2ECase(
        failure="bmv2_switch_down",
        scenario="p4_dc_fabric",
        env_run_args=("-s", "s"),
        inject_seed=0,
        sleep_after_inject_sec=1.0,
    ),
    FailureE2ECase(
        failure="host_static_blackhole",
        scenario="min3clos",
        env_run_args=(),
        topo_size="",
        inject_params={"host_name": "leaf1"},
        sleep_after_inject_sec=2.0,
    ),
    *(
        FailureE2ECase(
            failure=failure,
            scenario="isp_dfn-bwin",
            topo_size="",
            env_run_args=("--backend", "containerlab", "--igp", "isis"),
            deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": False},
            inject_params={"host_name": "berlin"},
        )
        for failure in (
            "isis_circuit_level_mismatch",
            "isis_authentication_mismatch",
        )
    ),
    *(
        FailureE2ECase(
            failure=failure,
            scenario="isp_abilene",
            topo_size="",
            env_run_args=(
                "--backend",
                "containerlab",
                "--igp",
                "ospf",
                "--bgp-mode",
                "ebgp",
            ),
            deploy_options={"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
            inject_params={
                "host_name": "atlang",
                **(
                    {"intf_name": "e1-1"}
                    if failure == "ospf_hello_interval_mismatch"
                    else {}
                ),
            },
        )
        for failure in (
            "ospf_duplicate_router_id",
            "ospf_hello_interval_mismatch",
            "ospf_neighbor_missing",
        )
    ),
    *(
        FailureE2ECase(
            failure="bgp_md5_password_mismatch",
            scenario="isp_abilene",
            topo_size="",
            env_run_args=(
                "--backend",
                "containerlab",
                "--igp",
                igp,
                "--bgp-mode",
                mode,
            ),
            deploy_options={"igp": igp, "bgp_mode": mode, "rpki": False},
        )
        for igp, mode in (("isis", "ibgp_rr"), ("ospf", "ebgp"))
    ),
    *(
        FailureE2ECase(
            failure="link_detach",
            scenario=scenario,
            env_run_args=("-s", "s"),
            inject_seed=0,
        )
        for scenario in ("dc_clos", "enterprise_branch", "sdn_l3_clos")
    ),
    *(
        FailureE2ECase(
            failure="incast_traffic_network_limitation",
            scenario=scenario,
            env_run_args=("-s", "s"),
        )
        for scenario in ("p4_dc_gateway", "p4_dc_fabric")
    ),
    FailureE2ECase(
        failure="p4runtime_pipeline_mismatch",
        scenario="p4_dc_fabric",
        env_run_args=("-s", "s"),
        inject_seed=0,
        sleep_after_inject_sec=2.0,
    ),
    FailureE2ECase("link_flap", "simple_bgp"),
    *(
        FailureE2ECase("link_flap", scenario, ("-s", "s"))
        for scenario in ("dc_clos", "campus_lan", "enterprise_branch")
    ),
    FailureE2ECase("link_flap", "k8s_lab", inject_seed=0),
    FailureE2ECase("link_flap", "min3clos"),
    *(
        FailureE2ECase("link_flap", scenario, ("-s", "s"))
        for scenario in ("p4_dc_fabric", "p4_dc_gateway", "sdn_l3_clos")
    ),
    FailureE2ECase(
        "link_flap",
        "isp_abilene",
        ("--igp", "ospf", "--bgp-mode", "ebgp"),
        deploy_options={"igp": "ospf", "bgp_mode": "ebgp", "rpki": False},
    ),
    FailureE2ECase("link_flap", "isp_abilene_ebgp_rpki"),
)
