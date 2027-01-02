import ipaddress
import json
import random
import re

from pydantic import BaseModel, Field

from nika.failures.base import CustomProbes, Failure, FailureDomain, build_verify_result
from nika.failures.rca import node_resource
from nika.failures.support import oracle
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.failures.support.frr import FRR_SAVE_COMMAND, frr_config_command
from nika.platforms.fault_ops import native_fault_ops
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.parallel import bounded_parallel_map
from nika.utils.polling import wait_until

_FLOOD_PREFIX_BASE = "198.19"
# Operator-style name for the de-aggregated more-specifics the peer advertises.
# The policy goes to every BGP router, as a fleet-wide push would, so it does
# not single out the two routers of the faulty session.
_FLOOD_PREFIX_LIST = "TE-MORE-SPECIFICS"


class BGPMaxPrefixExceededParams(BaseModel):
    """Parameters for injecting a BGP maximum-prefix session reset."""

    receiver_name: str = Field(
        description="Router that enforces maximum-prefix on the eBGP session."
    )
    peer_name: str = Field(
        description="eBGP peer that advertises an excessive prefix set."
    )
    neighbor_ip: str | None = Field(
        default=None,
        description="Peer address as seen from the receiver; resolved from inventory when omitted.",
    )
    maximum_prefix: int | None = Field(
        default=None,
        description="Receiver maximum-prefix threshold; derived from current received count when omitted.",
    )
    flood_count: int = Field(
        default=40,
        ge=5,
        description="Number of /24 test prefixes the peer advertises during inject.",
    )


class BGPMaxPrefixExceeded(Failure):
    """An excessive advertisement trips a receiver's terminating prefix limit.

    RFC 4486 section 3 defines Cease subcode 1, Maximum Number of Prefixes
    Reached. The receiver must hold the session down and withdraw its unique
    customer route, rather than merely reject excess routes.
    https://www.rfc-editor.org/rfc/rfc4486#section-3
    """

    root_cause_resource_match = "any"
    failure_domain = FailureDomain.ROUTING_CONTROL_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.routing_control_plane import bgp_probes as probes

        return CustomProbes(
            baseline=probes.max_prefix_baseline, symptom=probes.max_prefix_cease
        )

    root_cause_name = "bgp_max_prefix_exceeded"
    description = "BGP maximum-prefix limit is exceeded on a session."
    TAGS = ["bgp", "isp"]
    required_scenario_capabilities = frozenset({"bgp_customer_max_prefix"})
    required_protocols = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False}
    native_router_operations = frozenset(
        {
            "bgp_established_peers",
            "bgp_received_prefix_count",
            "bgp_asn",
            "bgp_prefix_limit",
            "set_bgp_prefix_limit",
            "bgp_prefix_limit_exceeded",
            "bgp_last_notification",
            "permit_bgp_prefixes",
            "advertise_bgp_prefixes",
            "has_bgp_route",
            "bgp_networks",
            "save_config",
            "restore_config",
            "reset_bgp_session",
            "ipv4_addresses",
        }
    )

    Params = BGPMaxPrefixExceededParams

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        """The session that carries the customer site's route (its only path)."""
        from nika.net_env.capabilities import require_isp_bgp

        params = require_isp_bgp(ctx.net_env).customer_session_target(
            ctx, cls.required_protocols
        )
        params["flood_count"] = "120"
        return params

    @classmethod
    def routing_validation_handler(cls):
        from nika.net_env.experiment_spec import RoutingFailureCheck
        from nika.net_env.routing_checks import FailureCheckHandler, max_prefix_impact

        def _build(design, case, ctx):
            params = case["inject"]
            receiver = params["receiver_name"]
            session = params["peer_name"], params["neighbor_ip"]
            peers = ctx.max_prefix_sessions[receiver]
            if session in peers:
                return None
            peers.add(session)
            suffix = "" if len(peers) == 1 else str(len(peers))
            return RoutingFailureCheck(
                name=f"benchmark-max-prefix{suffix}-{receiver}",
                failure=case["failure"],
                params=params,
                restore_nodes=(receiver, params["peer_name"]),
                expected_failed_ids=max_prefix_impact(
                    design.env.bgp_plan, design.healthy, ctx.selections, params
                ),
            )

        return FailureCheckHandler(build=_build)

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        from nika.failures.support.benchmark_targets import require_node_capability

        for key in ("receiver_name", "peer_name"):
            require_node_capability(ctx, cls.root_cause_name, inject.get(key), "bgp")

    symptom_desc = (
        "An eBGP peer advertises more prefixes than the receiver's configured "
        "maximum-prefix, resetting the session and withdrawing learned routes; "
        "a customer route learned only over that session leaves the receiver's "
        "AS, and the customer loses its service there."
    )

    @classmethod
    def runs_on_device_profile(cls, device_profile: str) -> bool:
        from nika.platforms.fault_ops import profile_fault_operations

        if {"frr_shell", "bgp_asn"} <= profile_fault_operations(device_profile):
            return True
        return super().runs_on_device_profile(device_profile)

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._max_prefix_state: dict | None = None

    def root_cause_resources(self, params: BGPMaxPrefixExceededParams):
        return [
            node_resource(params.receiver_name),
            node_resource(params.peer_name),
        ]

    def _frr(self, router: str, command: str) -> str:
        """Run ``command`` beside ``router``'s FRR: on the node, or through its platform."""
        ops = native_fault_ops(self, router, "frr_shell", frr_fallback=True)
        if ops is not None:
            return ops.frr_shell(command)
        if self.lab_backend != "kathara":
            raise RuntimeCapabilityError(
                f"{type(self).__name__}: {router!r} does not route with FRR."
            )
        return self.runtime.exec(router, command)

    def _configure_frr(self, router: str, *lines: str) -> None:
        self._frr(router, frr_config_command(*lines))
        self._frr(router, FRR_SAVE_COMMAND)

    def _bgp_inventory(self) -> dict:
        bgp = loaded_inventory(self.net_env).get("bgp")
        return bgp if isinstance(bgp, dict) else {}

    def _resolve_session(
        self, params: BGPMaxPrefixExceededParams
    ) -> tuple[str, str, str]:
        receiver = params.receiver_name
        peer = params.peer_name
        neighbor_ip = params.neighbor_ip
        if neighbor_ip:
            return receiver, peer, neighbor_ip

        # Prefer the lowest address in the receiver's records, then the
        # first usable reverse record when only the peer lists this session.
        forward: list[str] = []
        reverse = None
        for session in self._bgp_inventory().get("sessions") or []:
            if session.get("session_type") != "ebgp" or not session.get("remote_ip"):
                continue
            local = str(session.get("local_device") or "")
            remote = str(session.get("remote_device") or "")
            if (local, remote) == (receiver, peer):
                forward.append(str(session["remote_ip"]))
            elif (
                (local, remote) == (peer, receiver)
                and reverse is None
                and session.get("local_ip")
            ):
                reverse = str(session["local_ip"])
        if forward:
            return receiver, peer, min(forward)
        if reverse is not None:
            return receiver, peer, reverse

        raise RuntimeCapabilityError(
            f"{type(self).__name__} could not resolve eBGP neighbor IP for "
            f"receiver={receiver!r} peer={peer!r}; pass neighbor_ip or deploy "
            "isp with bgp_mode=ebgp."
        )

    def _neighbor_output(self, router: str, neighbor_ip: str) -> str:
        output = self._frr(
            router,
            f"vtysh -c 'show bgp neighbors {neighbor_ip}' 2>/dev/null || true",
        )
        if f"BGP neighbor is {neighbor_ip}," not in output:
            raise ValueError(f"Unreadable BGP neighbor {neighbor_ip} on {router!r}")
        return output

    def _session_established(self, router: str, neighbor_ip: str) -> bool:
        ops = native_fault_ops(self, router, "bgp_established_peers", frr_fallback=True)
        if ops is not None:
            return neighbor_ip in ops.bgp_established_peers()
        out = self._neighbor_output(router, neighbor_ip)
        return any(
            "bgp state" in line and "established" in line
            for line in out.lower().splitlines()
        )

    def _received_prefix_count(self, router: str, neighbor_ip: str) -> int:
        ops = native_fault_ops(
            self, router, "bgp_received_prefix_count", frr_fallback=True
        )
        if ops is not None:
            return ops.bgp_received_prefix_count(neighbor_ip)
        out = self._neighbor_output(router, neighbor_ip)
        for pattern in (
            r"Prefix received(?: count)?:\s*(\d+)",
            r"Accepted prefixes?:\s*(\d+)",
            r"prefixes received[:\s]+(\d+)",
        ):
            match = re.search(pattern, out, re.IGNORECASE)
            if match:
                return int(match.group(1))
        summary = self._frr(
            router, "vtysh -c 'show bgp summary json' 2>/dev/null || true"
        )
        peers = json.loads(summary)["ipv4Unicast"]["peers"]
        return int(peers[neighbor_ip]["pfxRcd"])

    def customer_route(self, receiver: str, peer: str) -> dict | None:
        """The scenario's customer route that ``receiver`` learns only from ``peer``."""
        site = self._bgp_inventory().get("customer_site")
        if (
            isinstance(site, dict)
            and site.get("partner") == receiver
            and site.get("provider") == peer
        ):
            return site
        return None

    def _has_route(self, router: str, prefix: str) -> bool:
        ops = native_fault_ops(self, router, "has_bgp_route", frr_fallback=True)
        if ops is not None:
            return ops.has_bgp_route(prefix)
        out = self._frr(
            router, f"vtysh -c 'show bgp ipv4 unicast {prefix}' 2>/dev/null || true"
        )
        if "Network not in table" in out:
            return False
        paths = re.search(r"Paths:\s*\((\d+) available", out)
        if f"BGP routing table entry for {prefix}" not in out or paths is None:
            raise ValueError(f"Unreadable BGP route {prefix} on {router!r}")
        return int(paths[1]) > 0

    def _business_prefix_missing(self, receiver: str, peer: str) -> bool:
        peer_prefixes, others = [], []
        for item in self._bgp_inventory().get("originated") or []:
            if not item.get("prefix"):
                continue
            device = str(item.get("device") or "")
            if device == peer:
                peer_prefixes.append(str(item["prefix"]))
            elif device != receiver:
                others.append(str(item["prefix"]))
        prefixes = peer_prefixes or others
        return not prefixes or any(not self._has_route(receiver, p) for p in prefixes)

    def _bgp_routers(self, receiver: str, peer: str) -> list[str]:
        """Every router with a BGP session in the inventory."""
        routers = {
            str(s.get("local_device") or "")
            for s in self._bgp_inventory().get("sessions") or []
        }
        return sorted({receiver, peer, *routers} - {""})

    def _flood_policy_maps(self, device: str) -> list[str]:
        config = self._frr(device, "vtysh -c 'show running-config'")
        maps = sorted(
            set(
                re.findall(
                    r"^\s*neighbor \S+ route-map ([A-Za-z0-9_.-]+) (?:in|out)$",
                    config,
                    re.M,
                )
            )
        )
        if not maps:
            raise RuntimeCapabilityError(
                "BGP flood setup requires bound import/export policies"
            )
        return maps

    def _install_flood_policy(self, device: str) -> None:
        ops = native_fault_ops(self, device, "permit_bgp_prefixes", frr_fallback=True)
        if ops is not None:
            ops.permit_bgp_prefixes("198.19.0.0/16", 24)
            return
        # Include solved import policies, not only the baseline policy names.
        lines = [
            f"ip prefix-list {_FLOOD_PREFIX_LIST} seq 5 permit 198.19.0.0/16 le 24"
        ]
        for policy in self._flood_policy_maps(device):
            lines += [
                f"route-map {policy} permit 1",
                f"match ip address prefix-list {_FLOOD_PREFIX_LIST}",
            ]
        self._frr(device, frr_config_command(*lines))

    def _remove_flood_policy(self, device: str) -> None:
        lines = [
            f"no route-map {policy} permit 1"
            for policy in self._flood_policy_maps(device)
        ]
        lines.append(f"no ip prefix-list {_FLOOD_PREFIX_LIST}")
        self._frr(device, frr_config_command(*lines))

    def _flood_prefixes(self, count: int, *, peer: str, neighbor_ip: str) -> list[str]:
        """Pick ``count`` /24s scattered within the flood /16, not a tidy block.

        Real de-aggregation/leak incidents (e.g. Optus 2023) announce many
        non-contiguous more-specifics, not one ascending sequential range.
        The selection is deterministic per session (seeded from the peer and
        neighbor address) so repeated runs of the same case see the same
        flood set.
        """
        rng = random.Random(f"{peer}|{neighbor_ip}")
        octets = list(range(256))
        rng.shuffle(octets)
        count = min(count, 256)
        return sorted(f"{_FLOOD_PREFIX_BASE}.{octet}.0/24" for octet in octets[:count])

    def _advertise_flood(self, peer: str, asn: int, prefixes: list[str]) -> list[str]:
        ops = native_fault_ops(self, peer, "advertise_bgp_prefixes", frr_fallback=True)
        if ops is not None:
            ops.advertise_bgp_prefixes(prefixes)
            return []
        lines: list[str] = []
        statics: list[str] = []
        config = self._frr(peer, "vtysh -c 'show running-config'")
        if not config.strip():
            raise RuntimeError(f"Unreadable FRR running-config on {peer!r}")
        if "no bgp network import-check" not in config:
            # FRR originates a ``network`` only when a matching route exists,
            # so back the announcements with discard routes under import check.
            statics = list(prefixes)
            lines.extend(f"ip route {prefix} Null0" for prefix in statics)
        lines += [f"router bgp {asn}", "address-family ipv4 unicast"]
        lines.extend(f"network {prefix}" for prefix in prefixes)
        self._configure_frr(peer, *lines)
        self._frr(peer, "vtysh -c 'clear ip bgp * soft out' 2>/dev/null || true")
        return statics

    def _withdraw_flood(
        self,
        peer: str,
        asn: int,
        prefixes: list[str],
        *,
        tracked_statics: list[str] | None = None,
    ) -> None:
        config = self._frr(peer, "vtysh -c 'show running-config'")
        if not config.strip():
            raise RuntimeError(
                f"Cannot read FRR running-config on {peer!r} to withdraw flood routes"
            )
        discovered = [p for p in prefixes if f"ip route {p} Null0" in config]
        flood_statics = re.findall(
            rf"ip route ({re.escape(_FLOOD_PREFIX_BASE)}\.\d+\.0/24) Null0",
            config,
        )
        statics = sorted(
            set(tracked_statics or []) | set(discovered) | set(flood_statics)
        )
        lines = [f"router bgp {asn}", "address-family ipv4 unicast"]
        lines.extend(f"no network {prefix}" for prefix in prefixes)
        if statics:
            lines += ["exit-address-family", "exit"]
            lines.extend(f"no ip route {prefix} Null0" for prefix in statics)
        self._configure_frr(peer, *lines)
        after = self._frr(peer, "vtysh -c 'show running-config'")
        if not after.strip():
            raise RuntimeError(
                f"Cannot verify FRR running-config on {peer!r} after flood withdrawal"
            )
        remaining = [
            prefix
            for prefix in set(prefixes) | set(statics)
            if f"ip route {prefix} Null0" in after
        ]
        if remaining:
            raise RuntimeError(
                f"Flood Null0 static routes remain on {peer!r} after withdrawal: "
                f"{sorted(remaining)[:5]}"
            )

    def _set_maximum_prefix(
        self, receiver: str, asn: int, neighbor_ip: str, limit: int | None
    ) -> None:
        if limit is not None:
            ops = native_fault_ops(
                self, receiver, "set_bgp_prefix_limit", frr_fallback=True
            )
            if ops is not None:
                ops.set_bgp_prefix_limit(neighbor_ip, limit)
                return
            command = f"neighbor {neighbor_ip} maximum-prefix {limit}"
        else:
            # Native recovery restores the saved config before reaching this path.
            command = f"no neighbor {neighbor_ip} maximum-prefix"
        self._configure_frr(
            receiver, f"router bgp {asn}", "address-family ipv4 unicast", command
        )

    def _wait_session_state(
        self,
        router: str,
        neighbor_ip: str,
        *,
        established: bool,
        timeout_s: float = 90.0,
        poll_s: float = 2.0,
    ) -> bool:
        return wait_until(
            lambda: self._session_established(router, neighbor_ip) == established,
            timeout_s,
            interval_s=poll_s,
        )

    def inject_fault(self, params: BGPMaxPrefixExceededParams):
        receiver, peer, neighbor_ip = self._resolve_session(params)
        self._saved_native_configs = {}
        self._native_peer_baseline = {}
        for host in (receiver, peer):
            ops = native_fault_ops(self, host, "save_config", frr_fallback=True)
            if ops is not None:
                self._saved_native_configs[host] = ops.save_config()
                self._native_peer_baseline[host] = ops.bgp_established_peers()
        if self._saved_native_configs and set(self._saved_native_configs) != {
            receiver,
            peer,
        }:
            raise RuntimeCapabilityError(
                "BGP maximum-prefix requires both session endpoints to use native profiles or FRR"
            )
        if self._saved_native_configs and self.customer_route(receiver, peer) is None:
            raise RuntimeCapabilityError(
                "BGP maximum-prefix requires the unique customer route in the deployed inventory"
            )
        if not self._session_established(receiver, neighbor_ip):
            # Allow BGP to finish converging after deploy.
            if not self._wait_session_state(
                receiver, neighbor_ip, established=True, timeout_s=180.0
            ):
                raise RuntimeError(
                    f"eBGP session {receiver}←{neighbor_ip} ({peer}) not Established "
                    "before maximum-prefix inject."
                )

        received = self._received_prefix_count(receiver, neighbor_ip)
        limit = params.maximum_prefix
        if limit is None:
            limit = max(received + 5, 10)
        flood_count = max(params.flood_count, limit + 15)
        prefixes = self._flood_prefixes(flood_count, peer=peer, neighbor_ip=neighbor_ip)

        receiver_asn = self._asn(receiver)
        peer_asn = self._asn(peer)

        self._set_maximum_prefix(receiver, receiver_asn, neighbor_ip, limit)
        # Confirm session still up with received < limit before the flood.
        if not self._session_established(receiver, neighbor_ip):
            raise RuntimeError(
                "maximum-prefix configuration unexpectedly reset the eBGP session "
                "before the peer flood."
            )
        if self._received_prefix_count(receiver, neighbor_ip) >= limit:
            raise RuntimeError(
                f"received prefixes already >= maximum-prefix {limit} before flood."
            )

        routers = self._bgp_routers(receiver, peer)
        # Native routers other than the endpoints get the flood permit too;
        # recovery restores their saved configuration.
        for host in routers:
            ops = native_fault_ops(self, host, "save_config")
            if ops is not None and host not in self._saved_native_configs:
                self._saved_native_configs[host] = ops.save_config()
        bounded_parallel_map(self._install_flood_policy, routers)
        statics = self._advertise_flood(peer, peer_asn, prefixes)

        self._wait_session_state(
            receiver, neighbor_ip, established=False, timeout_s=90.0
        )

        if self._session_established(receiver, neighbor_ip):
            # Force a refresh if FRR has not yet applied the limit.
            if not self._saved_native_configs:
                self._frr(
                    peer, "vtysh -c 'clear ip bgp * soft out' 2>/dev/null || true"
                )
            self._wait_session_state(
                receiver, neighbor_ip, established=False, timeout_s=60.0
            )

        self._max_prefix_state = {
            "receiver": receiver,
            "peer": peer,
            "neighbor_ip": neighbor_ip,
            "receiver_asn": receiver_asn,
            "peer_asn": peer_asn,
            "limit": limit,
            "prefixes": prefixes,
            "statics": statics,
        }
        self.logger.info(
            f"Injected bgp_max_prefix_exceeded: peer={peer} flooded "
            f"{len(prefixes)} prefixes toward receiver={receiver} "
            f"neighbor={neighbor_ip} maximum-prefix={limit}."
        )

    def verify_fault(self, params: BGPMaxPrefixExceededParams) -> dict:
        """Verify the live limit, the peer's larger prefix set, and the torn-down session.

        The limit and the flood are read from both routers' running configs;
        the receiver must hold the session down for the exceeded limit.
        """
        receiver, peer, neighbor_ip = self._resolve_session(params)
        ops = native_fault_ops(self, receiver, "bgp_prefix_limit", frr_fallback=True)
        if ops is not None:
            limit = ops.bgp_prefix_limit(neighbor_ip)
            held_for_limit = ops.bgp_prefix_limit_exceeded(neighbor_ip)
        else:
            receiver_cfg = self._frr(
                receiver, "vtysh -c 'show running-config' 2>/dev/null || true"
            )
            match = re.search(
                rf"neighbor {re.escape(neighbor_ip)} maximum-prefix (\d+)", receiver_cfg
            )
            limit = int(match.group(1)) if match else None
            neighbor = self._neighbor_output(receiver, neighbor_ip)
            held_for_limit = (
                "peer had exceeded the max. no. of prefixes" in neighbor.lower()
            )
        flood = len(self._discover_flood_prefixes(peer))
        session_down = not self._session_established(receiver, neighbor_ip)
        verified = (
            limit is not None and flood > limit and session_down and held_for_limit
        )
        details = {
            "receiver": receiver,
            "peer": peer,
            "neighbor_ip": neighbor_ip,
            "maximum_prefix": limit,
            "peer_flood_prefixes": flood,
            "session_down": session_down,
            "held_down_for_limit": held_for_limit,
        }
        site = self.customer_route(receiver, peer)
        if site is not None:
            # The customer route had no other way into the receiver's AS.
            stranded = not self._has_route(receiver, str(site["prefix"]))
            details["customer_prefix"] = site["prefix"]
            details["customer_route_withdrawn"] = stranded
            verified = verified and stranded
        return build_verify_result(self, verified, details)

    def oracle_playbook(
        self, params: BGPMaxPrefixExceededParams
    ) -> oracle.OraclePlaybook:
        receiver, peer, neighbor_ip = self._resolve_session(params)
        from nika.platforms.fault_ops import native_router_profile

        if native_router_profile(self.net_env, receiver):
            return oracle.OraclePlaybook(
                finding=(
                    f"{receiver} holds its session to {peer} down because the "
                    "peer exceeded its terminating prefix limit."
                ),
                steps=[
                    oracle.router_cli(
                        self.net_env,
                        receiver,
                        f"Read the prefix limit on {receiver}'s session to {peer}.",
                        oracle.contains(
                            r"maximum-prefix \d+|input.limit-process-routes-ipv4=\d+",
                            "the receiver configures a terminating prefix limit",
                        ),
                        frr=oracle.vtysh("show running-config"),
                        iosxr_command="show running-config router bgp",
                        routeros_command=(
                            "/routing/bgp/connection/print terse where "
                            f'remote.address="{neighbor_ip}"'
                        ),
                        evidence=True,
                    ),
                    oracle.router_cli(
                        self.net_env,
                        receiver,
                        f"Read why {receiver} holds the session to {peer} down.",
                        oracle.all_of(
                            oracle.contains(
                                r"peer had exceeded the max\. no\. of prefixes configured"
                                r"|^(?=[^\n]*remote\.address=)[^\n]*"
                                r"(?:^|\s)limit-exceeded(?:\s|$)",
                                "the session reports prefix overflow, distinguishing "
                                "it from authentication, TTL, and ACL failures",
                            ),
                            oracle.contains(
                                r"BGP state = Idle\b|^prefix-limit-established=0\s*$",
                                "the session is down now, rather than carrying a historical reset reason",
                            ),
                        ),
                        frr=oracle.vtysh(f"show bgp neighbors {neighbor_ip}"),
                        iosxr_command=f"show bgp neighbor {neighbor_ip}",
                        routeros_command=(
                            "/routing/bgp/session/print terse where "
                            f'remote.address="{neighbor_ip}"; '
                            ':put ("prefix-limit-established=" . '
                            "[/routing bgp session print count-only where "
                            f'remote.address="{neighbor_ip}" established=yes])'
                        ),
                        evidence=True,
                        attempts=12,
                        interval_sec=10,
                    ),
                    oracle.router_cli(
                        self.net_env,
                        peer,
                        f"Inspect the routes {peer} originates toward {receiver}.",
                        frr=oracle.vtysh("show bgp ipv4 unicast"),
                        iosxr_command="show bgp ipv4 unicast",
                        routeros_command="/ip/firewall/address-list/print terse",
                    ),
                ],
            )

        def peer_count(outputs) -> dict:
            match = re.search(
                r"Maximum prefixes allowed (\d+)", outputs.get("neighbor", "")
            )
            limit = match.group(1) if match else "0"
            # Count the routes the peer originates itself (next hop 0.0.0.0).
            command = (
                # FRR may print the next hop as 0.0.0.0(<hostname>).
                "n=$(vtysh -c 'show bgp ipv4 unicast' | grep -E ' 0\\.0\\.0\\.0[ (]' "
                "| grep -oE '[0-9.]+/[0-9]+' | sort -u | wc -l); "
                f'echo "originated=$n receiver_limit={limit}"; '
                f'[ "$n" -gt {limit} ] && echo EXCEEDS_LIMIT || true'
            )
            return {"host_name": peer, "command": command, "timeout": 20}

        steps = [
            oracle.shell(
                receiver,
                oracle.vtysh("show bgp summary") + " | tail -n +6",
                f"List the BGP sessions of {receiver}.",
                oracle.contains(
                    rf"^{re.escape(neighbor_ip)}\s.*\bIdle\b",
                    f"the eBGP session to {neighbor_ip} ({peer}) is down",
                ),
            ),
            oracle.shell(
                receiver,
                oracle.vtysh(f"show bgp neighbors {neighbor_ip}")
                + " | grep -E 'BGP state|Maximum prefixes|Last reset|"
                "exceeded the max|accepted prefixes'",
                f"Inspect why {receiver} holds the session to {peer} down.",
                oracle.all_of(
                    oracle.contains(r"BGP state = Idle", "the session is Idle"),
                    oracle.contains(
                        r"Maximum prefixes allowed \d+",
                        "a maximum-prefix limit is configured",
                    ),
                    oracle.contains(
                        r"exceeded the max\. no\. of prefixes",
                        f"{receiver} shut the session because {peer} exceeded it",
                    ),
                ),
                evidence=True,
                save_as="neighbor",
            ),
            oracle.OracleStep(
                f"Count the prefixes {peer} originates toward {receiver}.",
                "exec_shell",
                peer_count,
                oracle.contains(
                    r"^EXCEEDS_LIMIT$",
                    f"{peer} originates more prefixes than {receiver}'s limit",
                ),
                evidence=True,
            ),
        ]
        site = self.customer_route(receiver, peer)
        if site is not None:
            steps.append(
                oracle.shell(
                    receiver,
                    oracle.vtysh(f"show bgp ipv4 unicast {site['prefix']}"),
                    f"Check the customer route {site['prefix']} that only {peer} "
                    "provides.",
                    oracle.contains(
                        r"Network not in table", "the customer route is gone"
                    ),
                )
            )
        return oracle.OraclePlaybook(
            finding=(
                f"{peer} advertises more prefixes than the maximum-prefix limit "
                f"{receiver} enforces on their eBGP session, so {receiver} tore the "
                "session down and withdrew every route learned over it."
            ),
            steps=steps,
        )

    def _discover_flood_prefixes(self, peer: str) -> list[str]:
        ops = native_fault_ops(self, peer, "bgp_networks", frr_fallback=True)
        if ops is not None:
            flood_range = ipaddress.IPv4Network(f"{_FLOOD_PREFIX_BASE}.0.0/16")
            return sorted(
                p
                for p in ops.bgp_networks()
                if isinstance(network := ipaddress.ip_network(p), ipaddress.IPv4Network)
                and network.prefixlen == 24
                and network.subnet_of(flood_range)
            )
        conf = self._frr(peer, "vtysh -c 'show running-config' 2>/dev/null || true")
        found = re.findall(
            rf"network\s+({re.escape(_FLOOD_PREFIX_BASE)}\.\d+\.0/24)", conf
        )
        return sorted(set(found))

    def _asn(self, host: str) -> int:
        ops = native_fault_ops(self, host, "bgp_asn", frr_fallback=True)
        return (
            ops.bgp_asn()
            if ops is not None
            else self.runtime.frr_get_bgp_asn_number(host)
        )

    def recover_fault(self, params: BGPMaxPrefixExceededParams) -> dict:
        """Withdraw flood prefixes, remove max-prefix, restore eBGP convergence."""
        state = self._max_prefix_state or {}
        receiver, peer, neighbor_ip = self._resolve_session(params)
        receiver = str(state.get("receiver") or receiver)
        peer = str(state.get("peer") or peer)
        neighbor_ip = str(state.get("neighbor_ip") or neighbor_ip)
        saved = getattr(self, "_saved_native_configs", {})
        if saved:
            for host, config in saved.items():
                ops = native_fault_ops(self, host, "restore_config", frr_fallback=True)
                if ops is None:
                    raise RuntimeError(f"No native recovery provider for {host}")
                ops.restore_config(config)
            ops = native_fault_ops(
                self, receiver, "reset_bgp_session", frr_fallback=True
            )
            if ops is None:
                raise RuntimeError(f"No native recovery provider for {receiver}")
            ops.reset_bgp_session(neighbor_ip)

            def sessions_back():
                for host, peers in self._native_peer_baseline.items():
                    ops = native_fault_ops(
                        self, host, "bgp_established_peers", frr_fallback=True
                    )
                    if ops is None or not peers <= ops.bgp_established_peers():
                        return False
                return self._session_established(receiver, neighbor_ip)

            session_up = wait_until(sessions_back, 180)
            prefixes = state.get("prefixes", [])
        else:
            prefixes = list(state.get("prefixes") or [])
            if not prefixes:
                prefixes = self._discover_flood_prefixes(peer)
            if not prefixes:
                prefixes = self._flood_prefixes(
                    max(params.flood_count, 80), peer=peer, neighbor_ip=neighbor_ip
                )
            receiver_asn = int(state.get("receiver_asn") or self._asn(receiver))
            peer_asn = int(state.get("peer_asn") or self._asn(peer))

            tracked_statics = list(state.get("statics") or [])
            self._withdraw_flood(
                peer, peer_asn, prefixes, tracked_statics=tracked_statics
            )
            bounded_parallel_map(
                self._remove_flood_policy, self._bgp_routers(receiver, peer)
            )
            self._set_maximum_prefix(receiver, receiver_asn, neighbor_ip, None)
            self._frr(
                receiver,
                f"vtysh -c 'clear ip bgp {neighbor_ip}' 2>/dev/null || true",
            )
            self._frr(peer, "vtysh -c 'clear ip bgp * soft out' 2>/dev/null || true")

            session_up = self._wait_session_state(
                receiver, neighbor_ip, established=True, timeout_s=120.0
            )

        site = self.customer_route(receiver, peer)

        def routes_back() -> bool:
            if saved and site is None:
                return False
            if site is not None and not self._has_route(receiver, str(site["prefix"])):
                return False
            return not self._business_prefix_missing(receiver, peer)

        if saved:
            routes_ok = wait_until(routes_back, 60) if session_up else False
        else:
            routes_ok = routes_back()
            if session_up and not routes_ok:
                routes_ok = wait_until(routes_back, 15)
        ok = session_up and routes_ok
        details = {
            "receiver": receiver,
            "peer": peer,
            **({} if saved else {"neighbor_ip": neighbor_ip}),
            "session_established": session_up,
            "business_routes_restored": routes_ok,
            "withdrawn_prefixes": len(prefixes),
        }
        if not saved:
            self.logger.info(
                f"recover_fault bgp_max_prefix_exceeded: ok={ok} {details}"
            )
            self._max_prefix_state = None
        return {"verified": ok, "details": details}
