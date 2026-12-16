"""Shared BGP device selection and configuration parsing."""

import re
from collections.abc import Callable

from nika.failures.base import Failure
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.failures.support.frr import frr_config_command, frr_save_config
from nika.failures.support.polling import wait_until
from nika.failures.support.router_ops import RouterFaultOps, router_fault_ops
from nika.runtime.base import LabRuntime, RuntimeCapabilityError


def bgp_provider(failure: Failure, host: str, operation: str) -> RouterFaultOps | None:
    """Prefer native operations on either emulator, otherwise use FRR or SR Linux."""
    if failure.lab_backend not in ("containerlab", "kathara"):
        raise RuntimeCapabilityError(
            f"{type(failure).__name__} cannot {operation}: unsupported backend {failure.lab_backend!r}."
        )
    return router_fault_ops(failure, host)


def require_kathara(failure: Failure, operation: str) -> None:
    if failure.lab_backend != "kathara":
        hint = " (Kathara + FRR only)" if operation == "inject_fault" else ""
        raise RuntimeCapabilityError(
            f"{type(failure).__name__} cannot {operation}: unsupported backend "
            f"{failure.lab_backend!r}{hint}."
        )


def apply_export_policy(
    runtime: LabRuntime, router: str, neighbor: str, *commands: str
) -> None:
    """Persist a policy edit and refresh advertisements without resetting the session."""
    runtime.exec(router, frr_config_command(*commands))
    frr_save_config(runtime, router)
    runtime.exec(
        router, f"vtysh -c 'clear ip bgp {neighbor} soft out' 2>/dev/null || true"
    )


def wait_for_peers(
    established: Callable[[str], set[str]], host: str, baseline: set[str]
) -> bool:
    return bool(baseline) and wait_until(
        lambda: baseline <= established(host), 180, interval_s=3
    )


def profile_leaker(failure: Failure, bgp: dict, host_name: str) -> str:
    """Return the profile leaker; ``host_name`` must name it so GT matches inject."""
    leaker = str(bgp.get("leaker_device") or host_name)
    if host_name != leaker:
        raise RuntimeCapabilityError(
            f"{type(failure).__name__}: host_name={host_name!r} must be the "
            f"profile leaker_device {leaker!r}."
        )
    return leaker


def session_ip(bgp: dict, local: str, remote: str) -> str:
    """Address of ``remote`` on its BGP session with ``local`` (inventory)."""
    for session in bgp.get("sessions") or []:
        if (
            session.get("local_device") == local
            and session.get("remote_device") == remote
        ):
            return str(session.get("remote_ip") or "")
    return ""


_BGP_BLOCK_RE = re.compile(r"^router bgp \d+(?: vrf \S+)?$")
_NEIGHBOR_RE = re.compile(
    r"^\s+neighbor (\S+) (?:interface (?:v6only )?)?remote-as \S+"
)


def bgp_neighbors_by_instance(running_config: str) -> dict[str, list[str]]:
    """``router bgp`` block line -> neighbors (IP, interface, or peer group) with a remote AS."""
    blocks: dict[str, list[str]] = {}
    block = None
    for line in running_config.splitlines():
        if _BGP_BLOCK_RE.match(line):
            block = line
            blocks.setdefault(block, [])
        elif line and not line[0].isspace():
            block = None
        elif block and (match := _NEIGHBOR_RE.match(line)):
            if match[1] not in blocks[block]:
                blocks[block].append(match[1])
    return {key: value for key, value in blocks.items() if value}


def declared_ebgp(net_env, router: str) -> bool | None:
    """Whether ``router`` has an eBGP session, or ``None`` when nothing declares it.

    The BGP inventory answers first; otherwise the router's FRR design,
    including a converted router's, does.
    """
    from nika.net_env.native_routers import router_sketches

    bgp = loaded_inventory(net_env).get("bgp")
    sessions = bgp.get("sessions") if isinstance(bgp, dict) else None
    if sessions:
        return any(
            s.get("local_device") == router and s.get("session_type") == "ebgp"
            for s in sessions
        )
    if getattr(net_env, "lab", None) is None:
        return None
    sketch = router_sketches(net_env).get(router)
    if sketch is None:
        return None
    return _config_has_ebgp(sketch[0])


def _config_has_ebgp(config: str) -> bool:
    """Whether an FRR configuration has an eBGP neighbor."""
    local = re.search(r"^router bgp (\d+)\s*$", config, re.MULTILINE)
    remotes = re.findall(r"^\s+neighbor \S+ remote-as (\S+)", config, re.MULTILINE)
    return bool(local) and any(
        remote == "external" or (remote.isdigit() and remote != local[1])
        for remote in remotes
    )
