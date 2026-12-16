import ipaddress
import json
import re

from pydantic import BaseModel, Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.routing_control_plane.bgp_oracle import (
    oracle_bgp_config,
    oracle_bgp_peers,
)
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import choice
from nika.failures.support.bgp import bgp_neighbors_by_instance, wait_for_peers
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.router_ops import (
    native_fault_ops,
    native_router_profile,
    srl_api,
)
from nika.net_env.isp.inject_targets import business_originated
from nika.runtime.base import RuntimeCapabilityError
from nika.service.containerlab.srl_api import srl_json

# Read password presence without disclosing RouterOS's sensitive key value.
_ORACLE_ROS_PASSWORDS = (
    ":foreach c in=[/routing bgp connection find] do={ "
    ':put ("peer=" . [/routing bgp connection get $c remote.address] . '
    '" md5=" . ([:len [/routing bgp connection get $c tcp-md5-key]] > 0)) }'
)


def _oracle_password_peers(output: str) -> list[str]:
    """Neighbors with authentication in observed FRR, XR, or RouterOS output."""
    peers = re.findall(r"^\s*neighbor (\S+) password \S+", output, re.M)
    peers += [
        peer
        for peer, body in re.findall(
            r"^ neighbor (\S+)\n(.*?)^ !$", output, re.M | re.S
        )
        if re.search(r"^  password \S+", body, re.M)
    ]
    peers += [
        peer.split("@", 1)[0].split("/", 1)[0]
        for peer in re.findall(r"^peer=(\S+) md5=true\s*$", output, re.M)
    ]
    peers += re.findall(
        r"^set / network-instance default protocols bgp neighbor (\S+) authentication password \S+",
        output,
        re.M,
    )
    return sorted(set(peers))


class BGPMd5PasswordMismatchParams(BaseModel):
    """Parameters for configuring TCP MD5 on one side of one BGP session."""

    host_name: str = Field(description="Target router host name.")
    neighbor_ip: str | None = Field(
        default=None,
        description="Neighbor address; defaults to the lowest established IPv4 peer.",
    )


class BGPMd5PasswordMismatch(HostFailure):
    """A BGP neighbor requires TCP MD5 while its peer sends unsigned segments.

    RFC 2385 requires receivers to discard segments with a missing or invalid
    signature. Set a password on one router only and reset that session;
    the other router's authentication, TTL, policy and filters stay unchanged.
    Sources:
    https://www.rfc-editor.org/rfc/rfc2385
    https://docs.frrouting.org/en/latest/bgp.html#clicmd-neighbor-PEER-password-PASSWORD
    https://help.mikrotik.com/docs/spaces/ROS/pages/331612228/routing+bgp
    https://www.cisco.com/c/en/us/td/docs/ios_xr_sw/iosxr_r3-7/routing/command/reference/rr37bgp.html
    SR Linux neighbor authentication password:
    https://documentation.nokia.com/srlinux/24-10/books/routing-protocols/protocol-authentication.html
    """

    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.validation.symptom import bgp_md5_probes as probes

        return CustomProbes(
            baseline=probes.md5_baseline, symptom=probes.md5_paths_withdrawn
        )

    root_cause_name = "bgp_md5_password_mismatch"
    CONFUSABLE_WITH = ("bgp_acl_block", "bgp_ttl_security_mismatch")
    description = (
        "A BGP neighbor requires a TCP MD5 password configured on one side only."
    )
    symptom_desc = "A routing session fails and withdraws the paths learned through it."
    effect_protocol = "bgp"
    TAGS = ["bgp"]
    COMPATIBLE_COLUMNS = frozenset(
        {
            "dc_clos",
            "enterprise_branch",
            "isp_abilene/ebgp",
            "isp_abilene/ibgp_rr",
            "isp_dfn-bwin/ebgp",
            "isp_dfn-bwin/ibgp_rr",
        }
    )
    supported_backends = ("kathara", "containerlab")
    native_router_operations = frozenset(
        {
            "set_bgp_password",
            "bgp_password_configured",
            "bgp_established_peers",
            "reset_bgp_session",
            "ipv4_addresses",
            "bgp_received_prefixes",
        }
    )
    Params = BGPMd5PasswordMismatchParams
    RECORDED_ATTRS = ("neighbor_ip",)
    _PASSWORD = "r7Q4m2V9p6"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        plan = getattr(ctx.net_env, "bgp_plan", None)
        originators = sorted(
            {
                item["device"]
                for item in business_originated(getattr(plan, "inventory", {}))
            }
        )
        return {"host_name": choice(ctx.rng, originators, ctx.router0)}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        require_node_capability(
            ctx, cls.root_cause_name, inject.get("host_name"), "bgp"
        )
        plan = getattr(ctx.net_env, "bgp_plan", None)
        if plan is not None and inject.get("host_name") not in {
            item["device"] for item in business_originated(plan.inventory)
        }:
            raise ValueError(
                f"{cls.root_cause_name} needs a router with a declared BGP prefix"
            )

    def _established(self, host: str) -> set[str]:
        ops = native_fault_ops(self, host, "bgp_established_peers")
        if ops is not None:
            return ops.bgp_established_peers()
        if self.lab_backend == "containerlab":
            return {
                peer
                for peer, row in srl_api(self.runtime).srl_bgp_neighbors(host).items()
                if row["state"] == "established"
            }
        data = json.loads(self.runtime.exec(host, "vtysh -c 'show bgp neighbors json'"))
        return {
            peer
            for peer, state in data.items()
            if isinstance(state, dict) and state.get("bgpState") == "Established"
        }

    def _check_tcp_md5(self, host: str) -> None:
        if (self.lab_backend == "containerlab") and native_router_profile(
            self.net_env, host
        ) is None:
            return
        if native_fault_ops(self, host, "set_bgp_password") is not None:
            return
        import shlex

        # Exercise setsockopt in the router's network namespace before mutation.
        script = (
            "import socket,struct; s=socket.socket(); "
            "addr=struct.pack('HH4s8s',socket.AF_INET,0,socket.inet_aton('127.0.0.2'),b'\\0'*8); "
            "s.setsockopt(socket.IPPROTO_TCP,14,addr+b'\\0'*112+"
            "struct.pack('BBHi',0,0,4,0)+b'q83z'+b'\\0'*76); print('TCP_MD5SIG_OK')"
        )
        output = self.runtime.exec(host, f"python3 -c {shlex.quote(script)}")
        if "TCP_MD5SIG_OK" not in output:
            raise RuntimeCapabilityError(
                f"TCP_MD5SIG is unavailable on {host!r}: {output}"
            )

    def _password_configured(self, host: str, peer: str) -> bool:
        ops = native_fault_ops(self, host, "bgp_password_configured")
        if ops is not None:
            return ops.bgp_password_configured(peer)
        if self.lab_backend == "containerlab":
            config = srl_api(self.runtime).srl_exec_cli(
                host, "info flat from running network-instance default protocols bgp"
            )
            return peer in _oracle_password_peers(config)
        config = self.runtime.exec(host, "vtysh -c 'show running-config'")
        return bool(
            re.search(rf"^ neighbor {re.escape(peer)} password .+$", config, re.M)
        )

    def _set_password(self, host: str, peer: str, password: str | None) -> None:
        ops = native_fault_ops(self, host, "set_bgp_password")
        if ops is not None:
            ops.set_bgp_password(peer, password)
        elif (self.lab_backend == "containerlab") and native_router_profile(
            self.net_env, host
        ) is None:
            path = f"/network-instance default protocols bgp neighbor {peer} authentication"
            srl_api(self.runtime).srl_configure(
                host,
                f"{path} password {password}"
                if password
                else f"delete {path} password",
            )
            self._reset(host, peer)
            return
        else:
            config = self.runtime.exec(host, "vtysh -c 'show running-config'")
            block = next(
                (
                    b
                    for b, peers in bgp_neighbors_by_instance(config).items()
                    if peer in peers and " vrf " not in b
                ),
                None,
            )
            if block is None:
                raise RuntimeCapabilityError(
                    f"No default-instance BGP neighbor {peer!r} on {host!r}."
                )
            command = (
                f"neighbor {peer} password {password}"
                if password is not None
                else f"no neighbor {peer} password"
            )
            output = self.runtime.exec(host, frr_config_command(block, command))
            if "%" in output or "Error" in output:
                raise RuntimeCapabilityError(
                    f"BGP password command failed on {host!r}: {output}"
                )
            frr_save_config(self.runtime, host)
        self._reset(host, peer)

    def _reset(self, host: str, peer: str) -> None:
        ops = native_fault_ops(self, host, "reset_bgp_session")
        if ops is not None:
            ops.reset_bgp_session(peer)
        elif (self.lab_backend == "containerlab") and native_router_profile(
            self.net_env, host
        ) is None:
            srl_api(self.runtime).srl_exec_cli(
                host,
                f"tools network-instance default protocols bgp neighbor {peer} reset-peer",
            )
            return
        else:
            self.runtime.exec(host, f"vtysh -c 'clear bgp {peer}'")

    def select_neighbor(self, params: BGPMd5PasswordMismatchParams) -> str:
        """Select an established IPv4 neighbor before baseline or injection."""
        peers = self._established(params.host_name)
        selected = params.neighbor_ip or getattr(self, "neighbor_ip", None)
        if not selected:
            addresses = sorted(
                ipaddress.IPv4Address(p)
                for p in peers
                if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", p)
            )
            selected = str(addresses[0]) if addresses else None
        if selected is None or str(ipaddress.IPv4Address(selected)) not in peers:
            raise RuntimeCapabilityError(
                f"No established IPv4 BGP peer {selected!r} on {params.host_name!r}."
            )
        self.neighbor_ip = selected
        return selected

    def inject_fault(self, params: BGPMd5PasswordMismatchParams):
        host = params.host_name
        peer = self.select_neighbor(params)
        self._check_tcp_md5(host)
        if self._password_configured(host, peer):
            raise RuntimeCapabilityError(
                f"BGP neighbor {peer} on {host!r} already uses TCP MD5."
            )
        self._healthy_peers = self._established(host)
        self._set_password(host, peer, self._PASSWORD)

    def verify_fault(self, params: BGPMd5PasswordMismatchParams) -> dict:
        peer = getattr(self, "neighbor_ip", None)
        configured = bool(peer) and self._password_configured(params.host_name, peer)
        peers = self._established(params.host_name)
        return build_verify_result(
            self,
            configured and peer not in peers,
            {
                "host": params.host_name,
                "neighbor_ip": peer,
                "password_configured": configured,
                "established_peers": sorted(peers),
            },
        )

    def oracle_playbook(
        self, params: BGPMd5PasswordMismatchParams
    ) -> oracle.OraclePlaybook:
        host = params.host_name
        peers = oracle_bgp_peers(self.net_env, host)
        if not peers:
            raise RuntimeCapabilityError(f"No BGP peer declared for {host}.")
        config = oracle.router_cli(
            self.net_env,
            host,
            f"Inspect TCP MD5 authentication on {host}'s BGP neighbors.",
            oracle.Check(
                "a BGP neighbor requires TCP MD5 authentication",
                lambda o: bool(_oracle_password_peers(o)),
            ),
            frr=oracle.vtysh("show running-config"),
            iosxr_command="show running-config router bgp",
            routeros_command=_ORACLE_ROS_PASSWORDS,
            srl_command="info flat from running network-instance default protocols bgp neighbor * authentication",
            evidence=True,
            save_as="md5_config",
        )

        def neighbor_args(outputs):
            # Select the neighbor from the observed authentication configuration.
            observed = outputs.get("md5_config", "")
            authenticated = _oracle_password_peers(observed)
            if authenticated:
                neighbor = authenticated[0]
            else:
                # A sham, ACL or TTL fault has no password. Still observe a
                # configured session. The separate password check must fail.
                match = re.search(r"^\s*neighbor ([0-9.]+) remote-as ", observed, re.M)
                if not match:
                    raise ValueError("No configured IPv4 BGP neighbor was observed")
                neighbor = str(ipaddress.IPv4Address(match[1]))
            return oracle.router_cli(
                self.net_env,
                host,
                "Read the authenticated neighbor's session state.",
                frr=oracle.vtysh(f"show bgp neighbors {neighbor}"),
                iosxr_command=f"show bgp neighbor {neighbor}",
                routeros_command=(
                    "/routing/bgp/session/print terse; "
                    ":local up 0; "
                    ":foreach s in=[/routing bgp session find where established=yes] do={ "
                    # Session addresses can carry an @VRF suffix.
                    ":local addr [:tostr [/routing bgp session get $s remote.address]]; "
                    ':set addr [:pick $addr 0 [:find ($addr . "@") "@"]]; '
                    f':if ($addr="{neighbor}") do={{ :set up ($up + 1) }} }}; '
                    ':put ("authenticated-established=" . $up)'
                ),
                srl_command=f"info flat from state network-instance default protocols bgp neighbor {neighbor} session-state",
            ).resolve_args(outputs)

        steps = [
            config,
            oracle.OracleStep(
                "Read the session state of the neighbor that requires TCP MD5.",
                config.tool,
                neighbor_args,
                oracle.contains(
                    r"BGP state = (?:Idle|Active|Connect|OpenSent|OpenConfirm)\b"
                    r"|^authenticated-established=0\s*$|session-state (?:idle|active|connect|opensent|openconfirm)\b",
                    "the authenticated session is not Established",
                ),
                evidence=True,
                attempts=18,
                interval_sec=10,
            ),
        ]

        def srl_unauthenticated(output):
            data = srl_json(output)
            if not data:
                return True
            bgp = data["network-instance"][0]["protocols"]["bgp"]
            return not any(
                n.get("authentication", {}).get("password")
                or n.get("authentication", {}).get("keychain")
                for n in bgp.get("neighbor", [])
            )

        for peer in peers:
            if (
                getattr(self.net_env, "backend", None) == "containerlab"
            ) and native_router_profile(self.net_env, peer) is None:
                steps.extend(
                    [
                        oracle.srl(
                            peer,
                            "info flat from running network-instance default protocols bgp neighbor * peer-group",
                            f"Read {peer}'s configured BGP neighbors.",
                            oracle.Check(
                                "the peer has configured BGP neighbors",
                                oracle_bgp_config,
                            ),
                            evidence=True,
                        ),
                        oracle.srl(
                            peer,
                            "info from running network-instance default protocols bgp neighbor * authentication | as json",
                            f"Inspect authentication on {peer}'s BGP neighbors.",
                            oracle.Check(
                                "the configured peer has no BGP authentication password or keychain",
                                srl_unauthenticated,
                            ),
                            evidence=True,
                        ),
                    ]
                )
                continue
            steps.append(
                oracle.router_cli(
                    self.net_env,
                    peer,
                    f"Compare {peer}'s BGP authentication with {host}'s requirement.",
                    oracle.Check(
                        "the peer has BGP neighbors but no TCP MD5 password, "
                        "proving authentication is one-sided rather than an ACL or TTL fault",
                        lambda o: (
                            oracle_bgp_config(o) and not _oracle_password_peers(o)
                        ),
                    ),
                    frr=oracle.vtysh("show running-config"),
                    iosxr_command="show running-config router bgp",
                    routeros_command=_ORACLE_ROS_PASSWORDS,
                    evidence=True,
                )
            )
        return oracle.OraclePlaybook(
            finding=f"{host} requires TCP MD5 on a BGP session whose peer has no password.",
            steps=steps,
        )

    def recover_fault(self, params: BGPMd5PasswordMismatchParams) -> dict:
        peer = getattr(self, "neighbor_ip", None)
        healthy = getattr(self, "_healthy_peers", set())
        if peer and healthy:
            self._set_password(params.host_name, peer, None)
        restored = wait_for_peers(self._established, params.host_name, healthy)
        return {
            "verified": restored
            and peer is not None
            and not self._password_configured(params.host_name, peer),
            "details": {
                "host": params.host_name,
                "neighbor_ip": peer,
                "established_peers": sorted(self._established(params.host_name)),
            },
        }
