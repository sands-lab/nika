from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from nika.failures.base import Failure
from nika.runtime.base import LabRuntime, RuntimeCapabilityError

pytestmark = pytest.mark.unit


class _StubRuntime(LabRuntime):
    def __init__(self, responses: dict[tuple[str, str], str] | None = None) -> None:
        self._responses = responses or {}
        self.calls: list[tuple[str, str]] = []

    @property
    def lab_name(self) -> str:
        return "stub_lab"

    def deploy(self) -> None:
        pass

    def destroy(self) -> None:
        pass

    def exists(self) -> bool:
        return True

    def inspect(self) -> list[dict]:
        return []

    def list_nodes(self) -> list[str]:
        return ["pc1", "client1", "router1"]

    def exec(self, node: str, cmd: str, *, timeout: float = 10.0) -> str:
        self.calls.append((node, cmd))
        if (node, cmd) in self._responses:
            return self._responses[(node, cmd)]
        # Default: nft availability probe used by NFTableMixin.add_nft_drop_rule.
        if "echo OK" in cmd and "echo MISSING" in cmd:
            return "OK\n"
        if "apt-get install" in cmd and "nftables" in cmd:
            return ""
        # Checked nft commands append an exit-status marker.
        if "__rc=" in cmd:
            return "\n__rc=0\n"
        if "echo DHCPD_READY" in cmd:
            return "DHCPD_READY\n"
        return ""

    def get_container(self, node: str):
        container = MagicMock()
        container.status = self._responses.get(("__status__", node), "running")
        container.reload = MagicMock()
        return container

    def pause(self, node: str) -> None:
        pass

    def unpause(self, node: str) -> None:
        pass


class _LimitedRuntime(_StubRuntime):
    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset({"exec"})


class _CapabilityFailure(Failure):
    root_cause_name = "capability_failure"
    required_capabilities = ("tc",)


class LabOpsTest:
    def test_has_capability(self):
        runtime = _StubRuntime()

        assert runtime.has_capability("exec")

        assert runtime.has_capability("tc")

        assert not runtime.has_capability("unsupported")

    def test_require_capabilities_passes_for_supported_capabilities(self):
        runtime = _StubRuntime()
        runtime.require_capabilities("exec", "interface")

    def test_require_capabilities_raises_clear_error_for_missing_capability(self):
        runtime = _LimitedRuntime()
        with pytest.raises(
            RuntimeCapabilityError, match="tc.*Supported capabilities: exec"
        ):
            runtime.require_capabilities("tc")

    def test_semantic_operation_raises_clear_error_for_missing_capability(self):
        runtime = _LimitedRuntime()
        with pytest.raises(RuntimeCapabilityError, match="does not support.*tc"):
            runtime.tc_show_intf("pc1", "eth0")

    def test_failure_runtime_capability_check_uses_runtime_declaration(self):
        failure = _CapabilityFailure()
        failure.runtime = _LimitedRuntime()
        failure.net_env = object()
        with pytest.raises(
            RuntimeCapabilityError, match="capability_failure|_CapabilityFailure.*tc"
        ):
            failure.check_runtime_compatible(operation="inject_fault")

    def test_get_interface_operstate(self):
        runtime = _StubRuntime({("pc1", "cat /sys/class/net/eth0/operstate"): "down\n"})

        assert runtime.get_interface_operstate("pc1", "eth0") == "down"

    def test_address_lookup_excludes_telemetry_before_interface_preference(self):
        links = [
            {"ifname": name, "addr_info": [{"family": "inet", "local": ip}]}
            for name, ip in [
                ("eth0", "172.28.0.2"),
                ("eth1", "172.28.0.3"),
                ("eth2", "192.0.2.7"),
            ]
        ]
        runtime = _StubRuntime({("pc1", "ip -j addr"): json.dumps(links)})
        assert runtime.get_host_ip("pc1") == "192.0.2.7"
        assert runtime.get_data_plane_host_ip("pc1") == "192.0.2.7"

    def test_get_host_ip_prefers_interface(self):
        addr_json = json.dumps(
            [
                {
                    "ifname": "eth0",
                    "addr_info": [
                        {"family": "inet", "local": "10.0.0.2", "prefixlen": 24}
                    ],
                }
            ]
        )
        runtime = _StubRuntime({("pc1", "ip -j addr"): addr_json})

        assert runtime.get_host_ip("pc1", "eth0", with_prefix=True) == "10.0.0.2/24"

    def test_get_default_gateway(self):
        route_json = json.dumps([{"dst": "default", "gateway": "10.0.0.1"}])
        runtime = _StubRuntime({("pc1", "ip -j route"): route_json})

        assert runtime.get_default_gateway("pc1") == "10.0.0.1"

    def test_json_parsers_report_exec_timeout(self):
        timeout = "[TIMEOUT] Command 'ip -j route' on 'pc1' exceeded 10s."
        runtime = _StubRuntime(
            {
                ("pc1", "ip -j route"): timeout,
                ("pc1", "ip -j addr"): timeout,
            }
        )

        with pytest.raises(RuntimeError, match="Timed out running `ip -j route`"):
            runtime.get_default_gateway("pc1")
        with pytest.raises(RuntimeError, match="Timed out running `ip -j addr`"):
            runtime.get_host_ip("pc1")
        with pytest.raises(RuntimeError, match="Timed out running `ip -j addr`"):
            runtime.get_host_interfaces("pc1")

    def test_add_nft_drop_rule_builds_commands(self):
        runtime = _StubRuntime()
        runtime.add_nft_drop_rule("router1", "tcp dport 179 drop")
        cmds = [cmd for _, cmd in runtime.calls]

        assert any("nft add table inet filter" in cmd for cmd in cmds)

        assert any("tcp dport 179 drop" in cmd for cmd in cmds)

    def test_add_nft_drop_rule_raises_on_nft_failure(self):
        class _FailingNft(_StubRuntime):
            def exec(self, node, cmd, *, timeout=10.0):
                if "__rc=" in cmd and "add rule" in cmd:
                    self.calls.append((node, cmd))
                    return "Error: syntax error\n__rc=1\n"
                return super().exec(node, cmd, timeout=timeout)

        with pytest.raises(RuntimeError, match="rc=1"):
            _FailingNft().add_nft_drop_rule("router1", "tcp dport 179 drop")

    def test_nft_chain_has_rule_matches_exact_rule(self):
        from nika.service.lab.nft_api import nft_chain_has_rule

        listing = (
            "table inet filter {\n\tchain input {\n"
            "\t\ttype filter hook input priority filter; policy accept;\n"
            "\t\tip saddr 10.0.0.1 tcp dport 6653 drop # handle 4\n\t}\n}\n"
        )
        assert not nft_chain_has_rule(listing, "tcp dport 6653 drop")
        assert nft_chain_has_rule(listing, "ip saddr 10.0.0.1 tcp dport 6653 drop")

    def test_node_status_paused(self):
        runtime = _StubRuntime({("__status__", "pc1"): "paused"})

        assert runtime.node_status("pc1") == "paused"

    def test_list_dhcp_client_nodes(self):
        runtime = _StubRuntime()

        assert runtime.list_dhcp_client_nodes() == ["pc1", "client1"]

    def test_dhcp_set_option_routers(self):
        from nika.service.lab.semantic_mixin import DHCPD_READY

        runtime = _StubRuntime()
        runtime.dhcp_set_option_routers("dhcp1", "192.168.1.0", "192.168.1.254")
        cmds = [cmd for _, cmd in runtime.calls]

        assert any("option routers 192.168.1.254" in cmd for cmd in cmds)

        assert any("systemctl restart isc-dhcp-server" in cmd for cmd in cmds)

        unready = _StubRuntime({("dhcp1", DHCPD_READY): ""})
        with pytest.raises(RuntimeError, match="not serving after a restart"):
            unready.dhcp_set_option_routers("dhcp1", "192.168.1.0", "192.168.1.254")

    def test_tc_set_netem_command(self):
        runtime = _StubRuntime()
        runtime.tc_set_netem("pc1", "eth0", corrupt=60)

        assert "corrupt 60%" in runtime.calls[0][1]

    def test_tc_set_tbf_accepts_host_name_alias(self):
        runtime = _StubRuntime()
        runtime.tc_set_tbf(
            host_name="pc1", intf_name="eth0", rate="1mbit", burst="64kb", limit="500kb"
        )

        assert "tbf rate 1mbit" in runtime.calls[0][1]

    def test_write_file_uses_base64(self):
        runtime = _StubRuntime()
        runtime.write_file("pc1", "/tmp/x.txt", "hello")

        assert "base64 -d" in runtime.calls[0][1]

    def test_frr_get_bgp_asn_number_from_summary(self):
        runtime = _StubRuntime(
            {
                (
                    "router1",
                    "vtysh -c 'show bgp summary' 2>/dev/null || true",
                ): "BGP router identifier 10.0.0.1, local AS number 65001 vrf-id 0\n"
            }
        )

        assert runtime.frr_get_bgp_asn_number("router1") == 65001

    def test_frr_get_bgp_asn_number_falls_back_to_running_config(self):
        runtime = _StubRuntime(
            {
                ("router1", "vtysh -c 'show bgp summary' 2>/dev/null || true"): "",
                (
                    "router1",
                    "vtysh -c 'show running-config' 2>/dev/null | "
                    "grep -E '^router bgp ' | awk '{print $3}' | head -n1",
                ): "2\n",
            }
        )

        assert runtime.frr_get_bgp_asn_number("router1") == 2

    def test_frr_get_bgp_asn_number_falls_back_to_frr_conf(self):
        from nika.service.lab import frr_api

        runtime = _StubRuntime(
            {
                ("router1", "vtysh -c 'show bgp summary' 2>/dev/null || true"): "",
                (
                    "router1",
                    "vtysh -c 'show running-config' 2>/dev/null | "
                    "grep -E '^router bgp ' | awk '{print $3}' | head -n1",
                ): "",
                ("router1", frr_api._BGP_ASN_FILE_CMD): "65000\n",
            }
        )

        assert runtime.frr_get_bgp_asn_number("router1") == 65000

    def test_frr_get_bgp_asn_number_retries_then_raises(self, monkeypatch):
        from nika.service.lab import frr_api

        sleeps: list[float] = []
        monkeypatch.setattr(frr_api.time, "sleep", lambda sec: sleeps.append(sec))
        runtime = _StubRuntime()

        with pytest.raises(ValueError, match="Could not determine BGP ASN"):
            runtime.frr_get_bgp_asn_number("router1")

        assert len(sleeps) == frr_api._BGP_ASN_ATTEMPTS - 1
        assert all(s == frr_api._BGP_ASN_RETRY_DELAY_SEC for s in sleeps)

    @pytest.mark.parametrize("bridge_address", ["172.17.0.4", "10.210.0.4"])
    def test_data_plane_ip_ignores_node_created_and_bridge_interfaces(
        self, monkeypatch, bridge_address
    ):
        from ipaddress import ip_network

        monkeypatch.setattr(
            "nika.service.lab.addresses._docker_bridge_networks",
            lambda: (ip_network(f"{bridge_address}/24", strict=False),),
        )
        links = [
            {"ifname": "lo", "addr_info": [{"family": "inet", "local": "127.0.0.1"}]},
            {
                "ifname": "flannel.1",
                "addr_info": [{"family": "inet", "local": "10.42.1.0"}],
            },
            {
                "ifname": "eth0",
                "addr_info": [
                    {"family": "inet", "local": "201.1.3.2", "prefixlen": 24}
                ],
            },
            # Kathara ``bridged`` nodes attach eth1 to Docker's default bridge.
            {
                "ifname": "eth1",
                "addr_info": [{"family": "inet", "local": bridge_address}],
            },
        ]
        runtime = _StubRuntime({("pc1", "ip -j addr"): json.dumps(links)})

        assert runtime.get_data_plane_host_ip("pc1") == "201.1.3.2"
        assert runtime.get_data_plane_host_ip("pc1", with_prefix=True) == (
            "201.1.3.2/24"
        )

    def test_frr_get_rpki_status_prefix_uses_supported_commands(self):
        from nika.service.lab.frr_api import FRRAPIMixin

        commands: list[str] = []

        class _FRR(FRRAPIMixin):
            def exec_cmd(self, node: str, cmd: str, **_kwargs) -> str:
                commands.append(cmd)
                return "\n__rc=0\n"

        runtime = _FRR()
        runtime.frr_get_rpki_status("router1", prefix="2001:db8::1/32")
        assert any("show rpki prefix 2001:db8::/32" in cmd for cmd in commands)
        assert any("show bgp ipv6 unicast 2001:db8::/32" in cmd for cmd in commands)

        commands.clear()
        runtime.frr_get_rpki_status("router1", prefix="203.0.113.7")
        assert any("show rpki prefix 203.0.113.7/32" in cmd for cmd in commands)
        assert any("show bgp ipv4 unicast 203.0.113.7'" in cmd for cmd in commands)

        with pytest.raises(ValueError):
            runtime.frr_get_rpki_status("router1", prefix="10.0.0.0/8'; reboot; '")

    @pytest.mark.parametrize(
        "output,running",
        [
            ("123 named\n", True),
            ("82 [named] <defunct>\n", False),
            ("82 [named] <defunct>\n123 named\n", True),
        ],
    )
    def test_process_running(self, output, running):
        runtime = _StubRuntime(
            {("pc1", "pgrep -a named 2>/dev/null || echo NONE"): output}
        )

        assert runtime.process_running("pc1", "named") is running

    def test_process_running_rejects_timeout_diagnostic(self):
        runtime = _StubRuntime(
            {
                (
                    "pc1",
                    "pgrep -a stress-ng 2>/dev/null || echo NONE",
                ): "[TIMEOUT] Command 'pgrep -a stress-ng' exceeded 10.0s."
            }
        )

        assert not runtime.process_running("pc1", "stress-ng")
        # An unreadable process list does not prove that the process is gone.
        assert not runtime.process_not_running("pc1", "stress-ng")

    def test_process_not_running(self):
        runtime = _StubRuntime(
            {("pc1", "pgrep -a dhcpd 2>/dev/null || echo NONE"): "NONE"}
        )

        assert runtime.process_not_running("pc1", "dhcpd")

    def test_pidfile_running(self):
        cmd = "if [ -f /tmp/x.pid ] && kill -0 $(cat /tmp/x.pid) 2>/dev/null; then echo running; else echo not_running; fi"
        runtime = _StubRuntime({("pc1", cmd): "running\n"})

        assert runtime.pidfile_running("pc1", "/tmp/x.pid")

    def test_interface_exists(self):
        runtime = _StubRuntime({("pc1", "ip link show eth0 2>&1"): "2: eth0: ..."})

        assert runtime.interface_exists("pc1", "eth0")

    def test_tc_qdisc_contains(self):
        runtime = _StubRuntime(
            {("pc1", "tc qdisc show dev eth0"): "qdisc netem ... corrupt 60%"}
        )

        assert runtime.tc_qdisc_contains("pc1", "eth0", "corrupt")

    def test_start_background_od_traffic(self):
        runtime = _StubRuntime()
        labels = runtime.start_background_od_traffic(
            {"pc1": {"pc1": 5, "pc2": 20, "pc3": 10}, "pc3": {"pc2": 30}},
            interval=10,
            unit="M",
            host_ips={"pc2": "10.0.0.2", "pc3": "10.0.0.3"},
        )

        # Diagonal demands are skipped, and each destination gets one port
        # per source.
        assert labels == ["pc1_to_pc2", "pc1_to_pc3", "pc3_to_pc2"]
        by_node: dict[str, list[str]] = {}
        for node, cmd in runtime.calls:
            by_node.setdefault(node, []).append(cmd)
        # One exec per host and phase, not one per flow.
        assert len(by_node["pc1"]) == 1
        assert len(by_node["pc2"]) == 1
        assert len(by_node["pc3"]) == 2
        # One-shot servers exit after their transfer instead of piling up.
        assert "iperf3 -s -1 -p $p" in by_node["pc2"][0]
        assert "for p in 5201 5202;" in by_node["pc2"][0]
        assert "iperf3 -c 10.0.0.2 -p 5201 -b 20M -t 10" in by_node["pc1"][0]
        assert "iperf3 -c 10.0.0.3 -p 5201 -b 10M -t 10" in by_node["pc1"][0]
        assert "iperf3 -c 10.0.0.2 -p 5202 -b 30M -t 10" in by_node["pc3"][1]
