"""Controller-side traffic control for Kathará bridges and Containerlab wires.

Mutations stay on the host ports, outside the namespaces exposed to agents.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from functools import cached_property
from pathlib import Path

from nika.config import runtime_dir
from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.shared.containers import isolated_container_pid
from nika.runtime.shared.link_faults import corrupt_commands, host_veth_for
from nika.runtime.shared.processes import process_command
from nika.utils.network_change_log import log_network_change

# Every host command here is a short iproute2/tc/nsenter call; a stuck sudo
# prompt or wedged netlink call must not hang fault injection forever.
_HOST_CMD_TIMEOUT_SEC = 60.0


def _flap_dir() -> Path:
    """Host directory of flap worker pidfiles, under the configured state directory."""
    return runtime_dir() / "link-flaps"


class HostTcController:
    """Apply a qdisc to the host peer of a lab-node interface."""

    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self._kathara = getattr(runtime, "backend", None) == "kathara"
        self._bridge_ports: dict[str, str] = {}

    @staticmethod
    def _run(*args: str) -> str:
        # Read-only iproute2 queries need no privilege in the host namespace.
        query = (
            args[:4] == ("ip", "-o", "link", "show")
            or args[:3] == ("ip", "link", "show")
            or (args[0] == "tc" and "show" in args[:4])
        )
        try:
            result = subprocess.run(
                args if query or os.geteuid() == 0 else ("sudo", "-n", *args),
                check=False,
                capture_output=True,
                text=True,
                timeout=_HOST_CMD_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeCapabilityError(
                f"host command timed out after {_HOST_CMD_TIMEOUT_SEC:.0f}s "
                f"({' '.join(args)})"
            ) from exc
        except FileNotFoundError as exc:
            raise RuntimeCapabilityError(
                f"host command is unavailable: {args[0]!r}. "
                "controller-host iproute2 (tc) is required."
            ) from exc
        if result.returncode:
            raise RuntimeCapabilityError(
                f"host command failed ({' '.join(args)}): {result.stderr.strip()}"
            )
        return result.stdout

    @cached_property
    def _docker_only(self) -> bool:
        if not self._kathara:
            return False
        if not shutil.which("tc") or not shutil.which("ip"):
            return True
        if os.geteuid() == 0:
            return False
        try:
            self._run("true")
        except RuntimeCapabilityError:
            return True
        return False

    @property
    def uses_docker(self) -> bool:
        """Whether traffic control runs in the daemon's network namespace via a helper."""
        return self._docker_only

    def _command(self, *args: str) -> str:
        if not self._docker_only:
            return self._run(*args)
        result = self._helper.exec_run(
            ["timeout", str(int(_HOST_CMD_TIMEOUT_SEC)), *args], demux=True
        )
        stdout, stderr = result.output
        if result.exit_code:
            raise RuntimeCapabilityError(
                f"Host control command failed: {(stderr or stdout or b'').decode(errors='replace')}"
            )
        return (stdout or b"").decode()

    @cached_property
    def _helper(self):
        """Share a control shell per lab on Docker-only hosts, outside the packet path."""
        from docker import errors as docker_errors

        from nika.net_env.utils.kathara.docker_files.docker_images import (
            ensure_nika_docker_images,
            nika_image,
        )
        from nika.runtime.shared.containers import docker_client

        containers = docker_client().containers
        lab = self.runtime.lab_name
        name = (
            "nika-host-tc-" + hashlib.blake2s(lab.encode(), digest_size=12).hexdigest()
        )
        labels = {"nika.lab_name": lab, "nika.host_tc": name}
        try:
            helper = containers.get(name)
        except docker_errors.NotFound:
            ensure_nika_docker_images([nika_image("base")])
            try:
                return containers.run(
                    nika_image("base"),
                    ["sleep", "infinity"],
                    name=name,
                    labels=labels,
                    network_mode="host",
                    cap_add=["NET_ADMIN"],
                    detach=True,
                )
            except docker_errors.APIError as exc:
                if exc.status_code != 409:
                    raise
                helper = containers.get(name)
        if any(helper.labels.get(k) != v for k, v in labels.items()):
            raise RuntimeCapabilityError(f"Unrelated container named {name}")
        return helper

    def bridge_veths(self, bridges: set[str]) -> str:
        """List all host ports so a third bridge member cannot go unnoticed."""
        if not os.path.isdir(f"/sys/class/net/{next(iter(bridges))}"):
            self._docker_only = True
        return self._command("ip", "-o", "link", "show")

    def _bridge_members(self, bridge: str) -> str:
        # A controller in its own network namespace can still use the
        # daemon's host network, even if the controller itself runs as root.
        if not os.path.isdir(f"/sys/class/net/{bridge}"):
            self._docker_only = True
        return self._command("ip", "-o", "link", "show", "master", bridge)

    def attachment_dev(
        self, node: str, intf: str, *, states: dict[tuple[str, str], str] | None = None
    ) -> str:
        """Resolve a single attachment, including a port on a shared LAN."""
        if self._kathara:
            from nika.runtime.kathara.bridge import bridge_attachment

            return bridge_attachment(
                self.runtime,
                node,
                intf,
                self._bridge_members,
                states=states,
                host_run=None if self._docker_only else self._run,
            )
        return self.peer_name(node, intf)

    def peer_name(
        self, node: str, intf: str, *, states: dict[tuple[str, str], str] | None = None
    ) -> str:
        """Resolve ``intf``'s host-side veth by its peer ifindex.

        Interface indexes are per network namespace, so a bare ifindex match
        can hit an unrelated host interface. The host row must also be a veth
        whose own peer (``@if<N>``) is ``intf``'s ifindex and whose peer lives
        in another namespace (``link-netnsid``).
        """
        if self._kathara:
            from nika.runtime.kathara.bridge import bridge_ends

            near, far = bridge_ends(
                self.runtime,
                node,
                intf,
                self._bridge_members,
                states=states,
                host_run=None if self._docker_only else self._run,
            )
            self._bridge_ports.update({near: far, far: near})
            return near
        pid = self._container_pid(node)
        indexes = self._command(
            *process_command(
                "netns-mount",
                str(pid),
                "cat",
                f"/sys/class/net/{intf}/iflink",
                f"/sys/class/net/{intf}/ifindex",
            ),
        ).split()
        if len(indexes) != 2 or not all(value.isdecimal() for value in indexes):
            raise RuntimeCapabilityError(
                f"could not resolve host peer for {node}:{intf}"
            )
        iflink, ifindex = indexes
        peer = host_veth_for(self._command("ip", "-o", "link", "show"), iflink, ifindex)
        if peer is not None:
            return peer
        raise RuntimeCapabilityError(
            f"host veth ifindex {iflink} for {node}:{intf} is absent"
        )

    def wire_partner(self, peer: str) -> str | None:
        """Other host end of the wire ``peer`` belongs to (``wires.py``), if any."""
        if self._kathara:
            try:
                return self._bridge_ports[peer]
            except KeyError as exc:
                raise RuntimeCapabilityError(
                    f"Unverified Kathara bridge port {peer!r}"
                ) from exc
        return self.ingress_redirect(peer)

    def ingress_redirect(self, peer: str) -> str | None:
        filters = self.ingress_filters(peer)
        match = re.search(r"redirect to device (\S+)\)", filters, re.IGNORECASE)
        return match.group(1) if match else None

    def wire_ends(self, peer: str) -> list[str]:
        """``peer`` and, on a wired link, the far end: a cable has two ends."""
        partner = self.wire_partner(peer)
        return [peer] if partner is None else [peer, partner]

    def egress_dev(
        self, node: str, intf: str, *, states: dict[tuple[str, str], str] | None = None
    ) -> str:
        """Host device that carries what ``node`` sends out of ``intf``."""
        peer = self.peer_name(node, intf, states=states)
        return self.wire_partner(peer) or peer

    def set_port_state(self, dev: str, state: str) -> None:
        if state not in ("up", "down"):
            raise ValueError(f"Invalid link state: {state}")
        self._command("ip", "link", "set", "dev", dev, state)

    def set_link_up(self, peer: str) -> None:
        errors = []
        for end in self.wire_ends(peer):
            try:
                self.set_port_state(end, "up")
            except RuntimeCapabilityError as exc:
                errors.append(f"{end}: {exc}")
        if errors:
            raise RuntimeCapabilityError("Failed to restore link: " + ", ".join(errors))

    def set_corrupt(self, node: str, intf: str, percentage: int) -> str:
        """Corrupt what ``node`` sends out of ``intf`` on its host-side wire end.

        Returns the host device. See ``corrupt_commands`` for how frames fail.
        """
        dev = self.egress_dev(node, intf)
        self._command(
            "sh", "-c", " && ".join(corrupt_commands(shlex.quote(dev), percentage))
        )
        log_network_change(
            f"host_tc corrupt on {node}:{intf} dev={dev} corrupt={percentage}%",
            mechanism="host_tc",
            host=node,
            intf=intf,
            peer=dev,
            params={"corrupt": percentage},
            action="netem_corrupt",
        )
        return dev

    def corrupt_configured(self, dev: str) -> bool:
        qdisc = self.qdisc(dev).lower()
        return "netem" in qdisc and "corrupt" in qdisc

    def add_clsact(self, dev: str) -> None:
        self._command("tc", "qdisc", "add", "dev", dev, "clsact")

    def delete_clsact(self, dev: str) -> None:
        self._command("tc", "qdisc", "del", "dev", dev, "clsact")

    def ingress_filters(self, dev: str, *, json: bool = False) -> str:
        return self._command(
            "tc", *(["-j"] if json else []), "filter", "show", "dev", dev, "ingress"
        )

    def egress_filters(self, dev: str, *, json: bool = False) -> str:
        """``tc`` egress filters on host device ``dev``."""
        return self._command(
            "tc", *(["-j"] if json else []), "filter", "show", "dev", dev, "egress"
        )

    def load_egress_bpf(self, dev: str, prio: int, path: str) -> None:
        self._command(
            "tc",
            "filter",
            "replace",
            "dev",
            dev,
            "egress",
            "prio",
            str(prio),
            "bpf",
            "da",
            "obj",
            path,
            "sec",
            "classifier",
        )

    def delete_egress_filter(self, dev: str, prio: int) -> None:
        self._command("tc", "filter", "del", "dev", dev, "egress", "prio", str(prio))

    def set_link_down(self, node: str, intf: str) -> tuple[str, str]:
        """Bring down a link so endpoints report operstate down.

        Downs the host-side veth ends (carrier loss). The node interface stays
        admin-up. Raises if this lab has no host peer for the link.
        """
        peer = self.peer_name(node, intf)
        changed = []
        try:
            for end in self.wire_ends(peer):
                self.set_port_state(end, "down")
                changed.append(end)
        except Exception:
            for end in changed:
                self.set_port_state(end, "up")
            raise
        log_network_change(
            f"host_tc link down via host peer {peer} for {node}:{intf}",
            mechanism="host_tc",
            host=node,
            intf=intf,
            peer=peer,
            action="link_down",
            mode="host_peer",
        )
        return "host_peer", peer

    def link_peer_down(self, peer: str) -> bool:
        output = self._command("ip", "link", "show", "dev", peer).lower()
        return "state down" in output

    def set_netem_loss(self, node: str, intf: str, percentage: float) -> str:
        peer = self.egress_dev(node, intf)
        self._command(
            "tc",
            "qdisc",
            "replace",
            "dev",
            peer,
            "root",
            "netem",
            "loss",
            f"{percentage:g}%",
        )
        log_network_change(
            f"host_tc netem loss on {node}:{intf} peer={peer} loss={percentage}%",
            mechanism="host_tc",
            host=node,
            intf=intf,
            peer=peer,
            params={"loss": percentage},
            action="netem_loss",
        )
        return peer

    def set_tbf(
        self,
        node: str,
        intf: str,
        rate: str,
        burst: str,
        limit: str,
    ) -> str:
        """Shape only the host egress. Never replace a lab node's own root queue."""
        peer = self.egress_dev(node, intf)
        self._command(
            "tc",
            "qdisc",
            "replace",
            "dev",
            peer,
            "root",
            "tbf",
            "rate",
            rate,
            "burst",
            burst,
            "limit",
            limit,
        )
        log_network_change(
            f"host_tc tbf on {node}:{intf} peer={peer} "
            f"rate={rate} burst={burst} limit={limit}",
            mechanism="host_tc",
            host=node,
            intf=intf,
            peer=peer,
            params={"rate": rate, "burst": burst, "limit": limit},
            action="tbf",
            mode="host_peer",
        )
        return peer

    def qdisc(self, peer: str) -> str:
        return self._command("tc", "qdisc", "show", "dev", peer)

    def tbf_overlimits(self, dev: str) -> int | None:
        """Return the TBF drops and overlimits, excluding transmitted bytes and packets."""
        output = self._command("tc", "-s", "qdisc", "show", "dev", dev)
        for block in re.split(r"^qdisc ", output, flags=re.MULTILINE):
            if block.startswith("tbf "):
                return sum(map(int, re.findall(r"(?:overlimits|dropped) (\d+)", block)))
        return None

    def clear(self, peer: str) -> str:
        """Remove a root impairment and return the live queues in one host call."""
        return self._command(
            "sh",
            "-ec",
            """queues=$(tc qdisc show dev "$1")
if printf '%s\n' "$queues" | grep -Eq '^qdisc (netem|tbf|prio) .* root( |$)'; then
    tc qdisc del dev "$1" root
    tc qdisc show dev "$1"
else
    printf '%s\n' "$queues"
fi""",
            "sh",
            peer,
        )

    def start_link_flap(self, peer: str, down_time: int, up_time: int) -> None:
        """Flap a host-side veth without putting fault state in the lab node."""
        if not self._docker_only:
            _flap_dir().mkdir(parents=True, exist_ok=True)
        pid_path = self._flap_pid_path(peer)
        worker = process_command(
            "flap", pid_path, str(down_time), str(up_time), *self.wire_ends(peer)
        )
        self._command(*worker)

    def link_flap_running(self, peer: str) -> bool:
        return (
            self._command(
                *process_command("running", self._flap_pid_path(peer))
            ).strip()
            == "running"
        )

    def stop_link_flap(self, peer: str) -> None:
        self._command(*process_command("stop", self._flap_pid_path(peer)))
        self.set_link_up(peer)

    @classmethod
    def cleanup_lab(
        cls, lab_name: str | None = None, *, all_labs: bool = False
    ) -> None:
        """Stop workers with verified birth identities in the requested scope."""
        if all_labs:
            prefix = ""
        elif lab_name:
            prefix = cls._flap_pid_prefix(lab_name)
        else:
            return
        for path in _flap_dir().glob(f"{prefix}*.pid"):
            cls._run(*process_command("stop", str(path)))

    def _flap_pid_path(self, peer: str) -> str:
        # A Docker-only worker lives in the per-lab helper and shares its lifetime.
        directory = Path("/run") if self._docker_only else _flap_dir()
        return str(
            directory / f"{self._flap_pid_prefix(self.runtime.lab_name)}{peer}.pid"
        )

    def _container_pid(self, node: str) -> int:
        container = self.runtime.get_container(node)
        pid = isolated_container_pid(container)
        namespaces = self._command(
            "stat", "-Lc", "%i", f"/proc/{pid}/ns/net", "/proc/1/ns/net"
        ).split()
        if len(namespaces) != 2 or namespaces[0] == namespaces[1]:
            raise RuntimeCapabilityError(
                f"Refusing host network namespace for lab node {node!r}"
            )
        return pid

    @staticmethod
    def _flap_pid_prefix(lab_name: str) -> str:
        lab_key = hashlib.blake2s(lab_name.encode(), digest_size=8).hexdigest()
        return f"{lab_key}-"
