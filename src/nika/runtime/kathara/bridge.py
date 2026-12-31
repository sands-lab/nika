"""Resolve host veth ports for a deployed Kathará Linux bridge."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.shared.containers import isolated_container_pid
from nika.runtime.shared.execution import exec_with_timeout
from nika.runtime.shared.link_faults import host_veth_for
from nika.utils.parallel import bounded_parallel_map


def _endpoint(runtime, endpoint: tuple[str, str]):
    """Match the live Docker network to the topology's interface number."""
    node, intf = endpoint
    container = runtime.get_container(node)
    isolated_container_pid(container)
    networks = container.attrs["NetworkSettings"]["Networks"]
    ids = [
        attachment.get("NetworkID") or ""
        for attachment in networks.values()
        if (attachment.get("DriverOpts") or {}).get("kathara.iface")
        == intf.removeprefix("eth")
    ]
    if len(ids) != 1 or not re.fullmatch(r"[a-f0-9]{64}", ids[0]):
        raise RuntimeCapabilityError(f"No unique Kathara network for {node}:{intf}")
    return ids[0], container


def sandbox_key(container) -> str | None:
    """Return Docker's pinned netns handle only at its canonical sandbox path."""
    settings = container.attrs["NetworkSettings"]
    sandbox = settings.get("SandboxID") or ""
    if not re.fullmatch(r"[a-f0-9]{64}", sandbox):
        return None
    key = f"/var/run/docker/netns/{sandbox[:12]}"
    return key if settings.get("SandboxKey") == key else None


def _port(
    container, node: str, intf: str, host_run: Callable[..., str | None] | None
) -> tuple[str, str, str]:
    # Use host iproute2 without entering the container's mount namespace.
    key = sandbox_key(container)
    if host_run is not None and key:
        try:
            row = host_run(
                "nsenter", f"--net={key}", "--", "ip", "-o", "link", "show", "dev", intf
            )
        except RuntimeCapabilityError:
            # The Docker daemon may be remote or its netns handles inaccessible.
            row = None
        if row is not None:
            match = re.match(
                rf"^(\d+): {re.escape(intf)}@if(\d+): .*\bstate (\w+)\b", row
            )
            if not match:
                raise RuntimeCapabilityError(f"Invalid veth at {node}:{intf}")
            return match[2], match[1], match[3].lower()

    paths = [
        f"/sys/class/net/{intf}/{field}" for field in ("iflink", "ifindex", "operstate")
    ]

    def read_port() -> str:
        code, output = container.exec_run(["cat", *paths])
        return output.decode(errors="replace") if code == 0 else ""

    values = exec_with_timeout(
        read_port, timeout=10, node=node, cmd="cat " + " ".join(paths)
    ).split()
    if len(values) != 3 or not all(value.isdecimal() for value in values[:2]):
        raise RuntimeCapabilityError(f"Could not read veth indexes for {node}:{intf}")
    return values[0], values[1], values[2]


def _resolve(
    runtime,
    endpoints: list[tuple[str, str]],
    count: int,
    members: Callable[[str], str],
    states: dict[tuple[str, str], str] | None,
    host_run: Callable[..., str | None] | None,
) -> list[str]:
    attachments = bounded_parallel_map(partial(_endpoint, runtime), endpoints)
    network = attachments[0][0]
    node, intf = endpoints[0]
    if any(other != network for other, _ in attachments):
        raise RuntimeCapabilityError(f"Endpoint network mismatch for {node}:{intf}")

    # Resolve both directions and bridge membership in parallel. Only publish
    # interface states after all rows have passed the reciprocal index checks.
    reads: list[Callable[[], str | tuple[str, str, str]]] = [
        partial(members, f"kt-{network[:12]}"),
        *(
            partial(_port, container, *endpoint, host_run)
            for endpoint, (_, container) in zip(endpoints, attachments, strict=True)
        ),
    ]
    results = bounded_parallel_map(lambda read: read(), reads)
    rows = results[0]
    ports = results[1:]
    assert isinstance(rows, str)
    resolved_ports = [port for port in ports if isinstance(port, tuple)]
    assert len(resolved_ports) == len(endpoints)
    raw_devices = [
        host_veth_for(rows, iflink, ifindex) for iflink, ifindex, _ in resolved_ports
    ]
    devices = [device for device in raw_devices if device]
    if (
        len(rows.splitlines()) != count
        or len(devices) != len(raw_devices)
        or len(set(devices)) != len(devices)
    ):
        reason = (
            "Unexpected bridge membership"
            if len(endpoints) == 1
            else "Expected two matching host veths"
        )
        raise RuntimeCapabilityError(f"{reason} at {node}:{intf}")
    if states is not None:
        states.update(
            (endpoint, port[2])
            for endpoint, port in zip(endpoints, resolved_ports, strict=True)
        )
    return devices


def _link(runtime, node: str, intf: str):
    try:
        if not re.fullmatch(r"eth[0-9]+", intf):
            raise ValueError("invalid interface")
        port = runtime._net_env.lab.machines[node].interfaces[int(intf[3:])]
        if port is None:
            raise ValueError("unused interface")
        if port.link.is_p2p():
            raise ValueError("direct link has no host port")
        return port.link
    except (KeyError, ValueError) as exc:
        raise RuntimeCapabilityError(f"No host attachment at {node}:{intf}") from exc


def bridge_attachment(
    runtime,
    node: str,
    intf: str,
    members: Callable[[str], str],
    *,
    states: dict[tuple[str, str], str] | None = None,
    host_run: Callable[..., str | None] | None = None,
) -> str:
    """Resolve only the selected machine's port on a shared segment."""
    link = _link(runtime, node, intf)
    (local,) = _resolve(
        runtime, [(node, intf)], len(link.machines), members, states, host_run
    )
    return local


def bridge_ends(
    runtime,
    node: str,
    intf: str,
    members: Callable[[str], str],
    *,
    states: dict[tuple[str, str], str] | None = None,
    host_run: Callable[..., str | None] | None = None,
) -> tuple[str, str]:
    """Resolve both ports in topology order and reject shared or unrelated links."""
    link = _link(runtime, node, intf)
    try:
        (peer,) = [
            machine for machine in link.machines.values() if machine.name != node
        ]
        (peer_number,) = [
            number
            for number, interface in peer.interfaces.items()
            if interface is not None and interface.link is link
        ]
    except (KeyError, ValueError) as exc:
        raise RuntimeCapabilityError(
            f"Link fault requires two endpoints at {node}:{intf}"
        ) from exc
    endpoints = [(node, intf), (peer.name, f"eth{peer_number}")]
    local, far = _resolve(runtime, endpoints, 2, members, states, host_run)
    return local, far
