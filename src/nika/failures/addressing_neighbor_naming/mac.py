import random
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    build_verify_result,
)
from nika.failures.rca.inventory import interface_on, topology_for_targets
from nika.failures.support.benchmark_targets import (
    choice_distinct,
    conflict_hosts,
    require_distinct_hosts,
    require_l2_capability,
    require_same_segment,
    same_segment_pairs,
    segment_host_pairs,
    segment_pair_options,
)
from nika.failures.support.oracle import (
    OraclePlaybook,
    OracleStep,
    all_of,
    contains,
    lacks,
    shell,
)

_MAC_RE = re.compile(r"link/ether ([0-9a-f]{2}(?::[0-9a-f]{2}){5})", re.IGNORECASE)


def _mac_of(output: str) -> str:
    match = _MAC_RE.search(output or "")
    return match.group(1).lower() if match else ""


def _mac_conflict_pair(net_env, rng: random.Random) -> tuple[str, str]:
    """Choose two hosts on a shared Layer-2 segment."""
    hosts = conflict_hosts(net_env)
    pairs = same_segment_pairs(net_env) or segment_host_pairs(net_env, hosts)
    if pairs:
        return rng.choice(pairs)
    if len(hosts) >= 2:
        pair = choice_distinct(rng, hosts, hosts[0])
        return pair[0], pair[1]
    topo = topology_for_targets(net_env)
    if topo:
        link = rng.choice(topo)
        device_a = link[0].split(":")[0]
        device_b = link[1].split(":")[0]
        return device_a, device_b
    pair = choice_distinct(rng, hosts, "pc1")
    return pair[0], pair[1]


# ==================================================================
# Failure: MAC address conflict
# ==================================================================


class MacAddressConflictParams(BaseModel):
    """Parameters for injecting a MAC address conflict fault."""

    host_name: str = Field(description="Target host/device receiving conflicting MAC.")
    host_name_2: str = Field(description="Peer device whose MAC is copied.")


class MacAddressConflict(Failure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import addressing_probes as probes

        return CustomProbes(
            baseline=probes.mac_conflict_baseline, symptom=probes.mac_conflict
        )

    root_cause_name = "mac_address_conflict"
    root_cause_owner = "interface"
    root_cause_resource_match = "any"
    description = "Two hosts share the same MAC address."
    TAGS = ["mac"]

    Params = MacAddressConflictParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        a, b = _mac_conflict_pair(ctx.net_env, ctx.rng)
        return {"host_name": a, "host_name_2": b}

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        pairs = same_segment_pairs(ctx.net_env)
        if pairs:
            return [{**base, "host_name": a, "host_name_2": b} for a, b in pairs]
        return segment_pair_options(ctx, base)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        require_distinct_hosts(ctx, cls.root_cause_name, inject)
        require_same_segment(ctx, cls.root_cause_name, inject)
        require_l2_capability(ctx, cls.root_cause_name, "mac-learning")

    def root_cause_resources(self, params: MacAddressConflictParams):
        primary = interface_on(self.net_env, params.host_name, "eth0")
        if params.host_name_2 == params.host_name:
            return [primary]
        return [primary, interface_on(self.net_env, params.host_name_2, "eth0")]

    def inject_fault(self, params: MacAddressConflictParams):
        device_0 = params.host_name
        device_1 = params.host_name_2
        self._original_mac = self.runtime.get_host_mac_address(device_0, "eth0")
        if not self._original_mac:
            raise RuntimeError(f"Cannot read the original MAC on {device_0}:eth0")
        target_mac = self.runtime.get_host_mac_address(device_1, "eth0")
        self.runtime.exec(device_0, f"ip link set dev eth0 address {target_mac}")
        self.logger.info(
            f"Injected MAC address conflict on {device_0} with MAC {target_mac} of {device_1}"
        )

    def recover_fault(self, params: MacAddressConflictParams) -> dict:
        original = getattr(self, "_original_mac", None)
        if original:
            self.runtime.exec(
                params.host_name, f"ip link set dev eth0 address {original}"
            )
        current = self.runtime.get_host_mac_address(params.host_name, "eth0")
        return build_verify_result(
            self,
            bool(original and current and current.lower() == original.lower()),
            {"host": params.host_name, "state_available": bool(original)},
        )

    def verify_fault(self, params: MacAddressConflictParams) -> dict:
        """Verify device_0's eth0 MAC matches device_1's eth0 MAC (conflict)."""
        device_0 = params.host_name
        device_1 = params.host_name_2
        mac_0 = self.runtime.get_host_mac_address(device_0, "eth0")
        mac_1 = self.runtime.get_host_mac_address(device_1, "eth0")
        verified = bool(mac_0 and mac_1 and mac_0.lower() == mac_1.lower())
        return build_verify_result(
            self,
            verified,
            {
                "device_0": device_0,
                "device_1": device_1,
                "mac_0": mac_0,
                "mac_1": mac_1,
            },
        )

    def oracle_playbook(self, params: MacAddressConflictParams) -> OraclePlaybook:
        host, peer = params.host_name, params.host_name_2

        def peer_mac_on_host(outputs) -> dict:
            mac = _mac_of(outputs.get("peer_link", ""))
            command = (
                f"ip -o link show dev eth0 | grep -io 'link/ether {mac}' "
                "|| echo MAC_DIFFERS"
                if mac
                else "echo PEER_MAC_UNKNOWN"
            )
            return {"host_name": host, "command": command, "timeout": 10}

        return OraclePlaybook(
            finding=(
                f"{host}:eth0 uses the same MAC address as {peer}:eth0, so "
                "switches and neighbors deliver their frames to the wrong host."
            ),
            steps=[
                shell(
                    host,
                    "ip -o link show dev eth0; ip -4 -br addr show dev eth0",
                    f"Read the MAC and address of {host}:eth0.",
                    contains(r"link/ether", "eth0 has a MAC address"),
                ),
                shell(
                    peer,
                    "ip -o link show dev eth0; ip -4 -br addr show dev eth0",
                    f"Read the MAC and address of {peer}:eth0, the host that lost traffic.",
                    contains(r"link/ether", "eth0 has a MAC address"),
                    save_as="peer_link",
                ),
                OracleStep(
                    f"Compare {host}:eth0's MAC with {peer}:eth0's MAC.",
                    "exec_shell",
                    peer_mac_on_host,
                    all_of(
                        contains(r"link/ether", f"{host}:eth0 carries {peer}'s MAC"),
                        lacks(
                            r"MAC_DIFFERS|PEER_MAC_UNKNOWN", "the MACs are identical"
                        ),
                    ),
                    evidence=True,
                ),
            ],
        )
