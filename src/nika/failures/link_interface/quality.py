"""Link quality failure implementations."""

import re
from dataclasses import replace

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    build_verify_result,
)
from nika.failures.link_interface.link import (
    _link_peer,
    _PointToPointLinkFault,
    _probe_ends,
)
from nika.failures.rca.inventory import (
    link_containing_endpoint,
    select_host_interface,
)
from nika.failures.support.benchmark_targets import (
    backbone_link_target,
    resolve_link_corruption_params,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    addr_step,
    carrier_read,
    compare,
    shell,
    toward,
)
from nika.runtime.shared.host_tc import HostTcController

# Receive-side integrity counters: IP header checksum failures and transport
# checksum failures.
_SNMP_CMD = "grep -E '^(Ip|Icmp|Tcp|Udp):' /proc/net/snmp"
_ERROR_FIELDS = {
    "Ip": ("InHdrErrors",),
    "Icmp": ("InCsumErrors",),
    "Tcp": ("InCsumErrors",),
    "Udp": ("InCsumErrors",),
}


def _integrity_errors(output: str) -> int | None:
    """Sum of header/checksum error counters in ``/proc/net/snmp`` text."""
    rows: dict[str, list[list[str]]] = {}
    for line in output.splitlines():
        proto, sep, rest = line.partition(":")
        if sep and proto in _ERROR_FIELDS:
            rows.setdefault(proto, []).append(rest.split())
    total, seen = 0, False
    for proto, fields in _ERROR_FIELDS.items():
        pair = rows.get(proto) or []
        if len(pair) < 2:
            continue
        values = dict(zip(pair[0], pair[1], strict=False))
        for name in fields:
            if values.get(name, "").isdigit():
                total += int(values[name])
                seen = True
    return total if seen else None


def _errors_grew(output: str, outputs) -> bool:
    before = _integrity_errors(outputs.get("corrupt_snmp", ""))
    after = _integrity_errors(output)
    return before is not None and after is not None and after > before


def _partial_loss(output: str) -> bool:
    match = re.search(r"(\d+(?:\.\d+)?)% packet loss", output)
    return match is not None and 0 < float(match.group(1)) < 100


class LinkPacketCorruptionParams(BaseModel):
    """Parameters for injecting a low-rate packet corruption fault."""

    host_name: str = Field(description="Target host name.")
    intf_name: str | None = Field(default=None, description="Target interface.")
    corruption_percentage: int = Field(default=8, description="Corruption percentage.")
    probe_dst_ip: str | None = Field(
        default=None, description="Optional probe destination override."
    )
    observer_device: str | None = Field(
        default=None, description="Optional probe source override."
    )
    symptom_host: str | None = Field(
        default=None,
        description="Optional probe source override (ISP stub hosts).",
    )
    peer_host: str | None = Field(
        default=None,
        description="Optional peer host for cross-subnet probe resolution.",
    )


class LinkPacketCorruption(_PointToPointLinkFault):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import corruption_probes as probes

        return CustomProbes(
            baseline=probes.link_corruption_baseline,
            symptom=probes.evaluate_link_corruption_symptom,
        )

    root_cause_name = "link_packet_corruption"
    # Goodput collapses only where the path forwards far faster than TCP
    # sustains under the loss; a 1 Mbit/s path is already near that rate.
    minimum_path_rate_kbps = 10_000
    description = "A faulty link corrupts a fraction of the frames it carries."
    Params = LinkPacketCorruptionParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        params = backbone_link_target(ctx)
        if params is not None:
            params["corruption_percentage"] = "10"
            return params
        return resolve_link_corruption_params(ctx)

    def _target_intf(self, params: LinkPacketCorruptionParams) -> str:
        return params.intf_name or select_host_interface(
            self.net_env, params.host_name, last=True
        )

    def root_cause_resources(self, params: LinkPacketCorruptionParams):
        intf = self._target_intf(params)
        return [link_containing_endpoint(self.net_env, params.host_name, intf)]

    def inject_fault(self, params: LinkPacketCorruptionParams):
        intf_name = self._target_intf(params)
        HostTcController(self.runtime).set_corrupt(
            params.host_name, intf_name, params.corruption_percentage
        )

    def verify_fault(self, params: LinkPacketCorruptionParams) -> dict:
        """Verify the hidden corrupt qdisc while both link ends stay up."""
        intf = self._target_intf(params)
        controller = HostTcController(self.runtime)
        states = {}
        dev = controller.egress_dev(params.host_name, intf, states=states)
        artifact_ok = controller.corrupt_configured(dev)
        artifact_details = {"host": params.host_name, "intf": intf, "wire_end": dev}
        link_ok, link_details = self._link_up(params, intf, states)
        return build_verify_result(
            self,
            artifact_ok and link_ok,
            {
                "artifact": {"verified": artifact_ok, **artifact_details},
                # Key kept for tests/support readers; holds link-state evidence only.
                "symptom": {"verified": link_ok, **link_details},
            },
        )

    def oracle_playbook(self, params: LinkPacketCorruptionParams) -> OraclePlaybook:
        host = params.host_name
        intf = self._target_intf(params)
        steps = [
            carrier_read(
                self.net_env,
                host,
                intf,
                up=True,
                purpose=f"Inspect {host}:{intf}, the attachment on the lossy paths.",
                evidence=False,
            )
        ]
        ends = _probe_ends(self.net_env, host, intf)
        if ends is None:
            raise ValueError(
                f"link_packet_corruption on {host}:{intf}: no addressed receiver "
                "beyond the link counts the corrupted frames"
            )
        src, (far, far_intf) = ends

        counters = shell(
            far,
            _SNMP_CMD,
            f"Read the IP and transport checksum error counters on {far}.",
        )

        steps += [
            addr_step(far, far_intf, "corrupt_peer"),
            replace(
                counters,
                expect=Check(
                    "the counters are readable",
                    lambda out: _integrity_errors(out) is not None,
                ),
                save_as="corrupt_snmp",
            ),
            toward(
                src,
                "corrupt_peer",
                "ping -c 200 -i 0.02 -s 1200 -W 1 {ip} | tail -2",
                f"Send 200 large probes from {src} across the link to {far}.",
                Check("some but not all probes are lost", _partial_loss),
                evidence=True,
            ),
            replace(
                counters,
                purpose=f"Read {far}'s checksum error counters again after the probes.",
                expect=compare(
                    f"{far} counted new IP header or checksum errors on frames "
                    "it received",
                    _errors_grew,
                ),
                evidence=True,
            ),
        ]
        return OraclePlaybook(
            finding=(
                f"The link on {host}:{intf} corrupts a fraction of the frames it "
                "carries: probes across it are lost and the "
                "receiver counts checksum errors."
            ),
            steps=steps,
        )

    def recover_fault(self, params: LinkPacketCorruptionParams) -> dict:
        """Remove controller-only injection and restore the logical link."""
        intf = self._target_intf(params)
        controller = HostTcController(self.runtime)
        dev = controller.egress_dev(params.host_name, intf)
        return {
            "verified": "netem" not in controller.clear(dev),
            "details": {"host": params.host_name, "intf": intf},
        }

    def _link_up(
        self,
        params: LinkPacketCorruptionParams,
        intf: str,
        states: dict[tuple[str, str], str],
    ) -> tuple[bool, dict]:
        host_operstate = states.get(
            (params.host_name, intf)
        ) or self.runtime.get_interface_operstate(params.host_name, intf)
        peer_ep = _link_peer(self.net_env, params.host_name, intf)
        peer_operstate = (
            states.get(peer_ep) or self.runtime.get_interface_operstate(*peer_ep)
            if peer_ep is not None
            else "unknown"
        )
        link_up = host_operstate == "up" and (peer_ep is None or peer_operstate == "up")
        return link_up, {
            "host_operstate": host_operstate,
            "peer_operstate": peer_operstate,
            "link_up": link_up,
        }
