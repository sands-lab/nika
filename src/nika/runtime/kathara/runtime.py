"""Kathara-backed LabRuntime implementation."""

from __future__ import annotations

import shutil
import time
from typing import TYPE_CHECKING, Any

from Kathara.manager.Kathara import Kathara
from Kathara.model.Link import BRIDGE_LINK_NAME

import nika.runtime.kathara.patch  # noqa: F401
from nika.platforms.spec import Backend
from nika.runtime.base import LabRuntime, RuntimeCapabilityError
from nika.runtime.kathara.bridge import sandbox_key
from nika.runtime.kathara.docker_utils import (
    get_machine_container,
    link_neighbors,
    list_lab_containers,
)
from nika.runtime.shared.containers import (
    docker_client,
    isolated_container_pid,
    lab_helpers,
    lift_cpu_cap,
    pause_container,
    remove_lab_helpers,
    run_labelled_helper,
    unpause_container,
)
from nika.runtime.shared.execution import (
    exec_with_timeout,
    merge_exec_output,
    without_shell_history,
)
from nika.runtime.shared.host_tc import HostTcController
from nika.runtime.shared.settings import lab_settings as _lab_settings
from nika.runtime.shared.shell import ShellResolver
from nika.runtime.spec import MachineInventory
from nika.utils.logger import log_error_event, log_event, log_warning_event
from nika.utils.parallel import bounded_parallel_map

if TYPE_CHECKING:
    from docker.models.containers import Container

    from nika.net_env.base import NetworkEnvBase


# One privileged call per lab. Pin each Docker sandbox before checking that it
# belongs to the running node and differs from the host's network namespace.
_PREPARE_SANDBOXES = r"""
printf '%s\0' "$@" | xargs -0 -P 8 -n 3 sh -ec '
    exec 3< "$1"
    test /proc/self/fd/3 -ef /proc/"$2"/ns/net
    test -e /proc/1/ns/net
    test ! /proc/self/fd/3 -ef /proc/1/ns/net
    exec nsenter --net=/proc/self/fd/3 -- sh -ec "$3"
' sh
"""


def _prepare_from_host(jobs: list[tuple[Container, str]]) -> bool:
    """Try one local batch before falling back to Docker exec."""
    if not (shutil.which("ethtool") and shutil.which("nsenter")):
        return False
    pids = bounded_parallel_map(isolated_container_pid, (c for c, _ in jobs))
    args = []
    for (container, script), pid in zip(jobs, pids, strict=True):
        key = sandbox_key(container)
        if not key:
            return False
        args.extend((key, str(pid), script))
    try:
        HostTcController._run("sh", "-ec", _PREPARE_SANDBOXES, "sh", *args)
    except RuntimeCapabilityError:
        # Remote Docker or no local privileges. Reapplying tx off is safe.
        return False
    return True


# Hosts such as Ubuntu 24.04 default to rp_filter=2, and a new network namespace
# inherits that IPv4 setting. Strict reverse-path filtering drops valid
# asymmetric ECMP, VRF, and VIP traffic, so lab nodes turn it off in their own
# namespace. The host's settings stay unchanged.
_CONTAINER_RP_FILTER = (
    "for f in /proc/sys/net/ipv4/conf/*/rp_filter; do "
    'echo 0 2>/dev/null > "$f" || true; done'
)


class KatharaRuntime(LabRuntime):
    """Wrap existing Kathara deploy/exec behavior without changing semantics."""

    def __init__(self, net_env: NetworkEnvBase) -> None:
        self._net_env = net_env
        self._instance = Kathara.get_instance()
        self._shell = ShellResolver()
        # Deploy mutates link metadata. Remember which bridges NIKA chose so
        # a fresh deployment of this lab gets the same forwarding behavior.
        self._implicit_bridges = set()

    @property
    def backend(self) -> Backend:
        return Backend.KATHARA

    def _exec_raw(self, node: str, cmd: str, *, timeout: float = 10.0) -> str:
        def _run() -> str:
            isolated_container_pid(self.get_container(node))
            result = self._instance.exec(
                machine_name=node,
                lab_name=self.lab_name,
                command=cmd,
                stream=False,
            )
            if not isinstance(result, tuple):
                raise RuntimeError(
                    "Kathara returned a stream for a non-streaming command"
                )
            stdout, stderr, _ = result
            return merge_exec_output(stdout, stderr)

        return exec_with_timeout(_run, timeout=timeout, node=node, cmd=cmd)

    def _preferred_shell(self, node: str) -> str | None:
        lab = self._net_env.lab
        if lab is None:
            return None
        machine = lab.machines.get(node)
        if machine is None or "shell" not in machine.meta:
            return None
        return machine.get_shell()

    @property
    def lab_name(self) -> str:
        name = self._net_env.name or self._net_env.require_lab().name
        if not name:
            raise ValueError("Kathara environment has no lab name.")
        return name

    def _machine_containers(self) -> list[Container]:
        return list(self._instance.get_machines_api_objects(lab_name=self.lab_name))

    def _link_count(self) -> int:
        """Number of this lab's collision-domain networks still on the host."""
        return len(self._instance.get_links_api_objects(lab_name=self.lab_name))

    def has_leftover_resources(self) -> bool:
        # A host-network controller can outlive both machines and bridges.
        return self._link_count() > 0 or bool(lab_helpers(self.lab_name))

    def _wait_deploy_ready(self, timeout: float) -> list[Container]:
        """Poll until every expected machine has a running container.

        Replaces hoping that a fixed sleep was long enough: on a loaded host
        containers can take far longer than 5s to come up, and tools that
        exec into a machine before it exists fail in confusing ways.
        """
        lab = self._net_env.lab
        expected = len(lab.machines) if lab and lab.machines else 0
        if expected == 0:
            return []
        deadline = time.monotonic() + timeout
        running = 0
        while time.monotonic() < deadline:
            containers = self._machine_containers()
            running = sum(c.status == "running" for c in containers)
            if running >= expected:
                return containers
            time.sleep(2.0)
        raise RuntimeError(
            f"Lab {self.lab_name}: only {running}/{expected} machines running "
            f"after {timeout:.0f}s (raise nika.lab.deploy_ready_timeout_sec "
            "in config/nika.yaml on slow hosts)"
        )

    def _prepare_interfaces(self, containers: list[Container]) -> None:
        """Turn off reverse-path filtering and complete checksums in each node."""
        lab = self._net_env.lab
        if lab is None:
            raise RuntimeError("Kathara lab is not initialized")

        jobs = []
        for container in containers:
            machine = lab.machines[container.labels["name"]]
            # A veth can defer the TCP checksum until after an injected bit
            # flip. Complete it at the sender, before any host-side classifier.
            lines = [_CONTAINER_RP_FILTER]
            lines.extend(
                f"ethtool -K eth{int(number)} tx off"
                for number, interface in machine.interfaces.items()
                if interface is not None
                and interface.link.name != BRIDGE_LINK_NAME
                and interface.link.is_bridge()
            )
            jobs.append((container, "\n".join(lines)))
        if not jobs or _prepare_from_host(jobs):
            return

        def prepare(job: tuple[Container, str]) -> None:
            container, script = job
            isolated_container_pid(container)
            command = ["/bin/sh", "-ec", script]
            if not container.exec_run(command).exit_code:
                return
            # Some vendor images do not ship ethtool.
            isolated_container_pid(container)
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
                nika_image,
            )

            ensure_nika_docker_images([nika_image("base")])
            run_labelled_helper(
                docker_client(),
                nika_image("base"),
                command,
                lab_name=self.lab_name,
                network_mode=f"container:{container.id}",
                cap_add=["NET_ADMIN"],
            )

        bounded_parallel_map(prepare, jobs)

    def _prepare_links(self) -> set[str]:
        """Select the Docker driver for every link before each SDK attempt."""
        lab = self._net_env.lab
        if lab is None:
            raise RuntimeError("Kathara lab is not initialized")
        wires = set()
        for link in lab.links.values():
            # Kathará adds the host bridge after deployment, then includes
            # it in plugin discovery on retry even though it skips creation.
            if link.name == BRIDGE_LINK_NAME:
                link.add_meta("type", "bridge")
                continue
            if link.is_hub():
                link.add_meta("type", "bridge")
                link.add_meta("ageing_time", 0)
                continue
            if not link.meta["type"]:
                link.add_meta("type", "bridge")
                self._implicit_bridges.add(link)
            if (
                link.meta["external"]
                or not link.is_bridge()
                or link not in self._implicit_bridges
            ):
                continue
            if len(link.machines) == 2:
                wires.add(link.name)
            elif len(link.machines) > 2:
                # Preserve flooding on shared LANs by disabling MAC learning.
                link.add_meta("ageing_time", 0)
        return wires

    def deploy(self) -> bool:
        """Deploy the lab, verify readiness, retry transient host failures.

        Returns True when this call deployed the lab, False when it already
        existed. Settling after deploy is the caller's job (see
        ``NetworkEnvBase.deploy``), so it can be skipped when a readiness
        verifier polls anyway.
        """
        # Strict probe: a Docker/Kathara API error must surface here instead
        # of being mistaken for "lab exists" and silently skipping deploy.
        if self._lab_present():
            log_event(
                "lab_deploy_skipped",
                f"Lab {self.lab_name} already exists; skipping deploy",
                lab_name=self.lab_name,
            )
            return False
        design = self._net_env.require_lab()
        self._net_env._ensure_docker_images()

        lab = _lab_settings()
        attempts = lab.deploy_attempts
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                wires = self._prepare_links()
                self._instance.deploy_lab(lab=design)
                containers = self._wait_deploy_ready(lab.deploy_ready_timeout_sec)
                self._prepare_interfaces(containers)
                from nika.runtime.kathara.wires import connect_wires

                connect_wires(self, containers, wires)
                return True
            except Exception as exc:  # noqa: BLE001 - includes docker APIError
                last_error = exc
                log_warning_event(
                    "lab_deploy_retry",
                    f"Deploy of lab {self.lab_name} failed "
                    f"(attempt {attempt}/{attempts}): {exc}",
                    lab_name=self.lab_name,
                    attempt=attempt,
                    attempts=attempts,
                )
                # Remove partial containers before the next deployment attempt.
                self.destroy()
                if attempt < attempts:
                    time.sleep(5.0 * attempt)
        raise RuntimeError(
            f"Lab {self.lab_name} failed to deploy after {attempts} attempts"
        ) from last_error

    def _remove_fault_helpers(self) -> None:
        """Stop link flaps, then remove every helper labelled for this lab."""
        try:
            HostTcController.cleanup_lab(self.lab_name)
        except Exception as exc:  # noqa: BLE001 - logged; the lab is still removed
            log_error_event(
                "lab_undeploy_error",
                f"Could not stop link flaps for {self.lab_name}: {exc}",
                lab_name=self.lab_name,
            )
        try:
            remove_lab_helpers(self.lab_name)
        except Exception as exc:  # noqa: BLE001 - the final check reports what remains
            log_error_event(
                "lab_undeploy_error",
                f"Could not remove helpers of {self.lab_name}: {exc}",
                lab_name=self.lab_name,
            )

    def destroy(self) -> None:
        """Undeploy the lab and VERIFY its containers are gone."""
        # Host-side link controllers are outside the Kathara lab inventory,
        # so remove only resources explicitly labelled for this lab.
        self._remove_fault_helpers()
        # undeploy_lab runs shutdown commands via an untimed docker exec in
        # each machine; under an injected CPU cap runc init starves forever.
        running = [
            container
            for container in self._machine_containers()
            if container.status == "running"
        ]
        try:
            bounded_parallel_map(lift_cpu_cap, running)
        except Exception as exc:  # noqa: BLE001 - best-effort CPU cap lift before undeploy
            log_error_event(
                "lab_undeploy_error",
                f"Could not lift CPU caps before undeploying {self.lab_name}: {exc}",
                lab_name=self.lab_name,
            )

        try:
            self._instance.undeploy_lab(lab_name=self.lab_name)
        except Exception as exc:  # noqa: BLE001 - log undeploy error and verify remaining resources
            log_error_event(
                "lab_undeploy_error",
                f"Could not undeploy lab {self.lab_name}: {exc}",
                lab_name=self.lab_name,
            )

        deadline = time.monotonic() + _lab_settings().undeploy_verify_timeout_sec
        retried = False
        while time.monotonic() < deadline:
            machines = len(self._machine_containers())
            # undeploy_lab removes links only after every machine call succeeds;
            # a failed machine removal leaves collision domains behind.
            helpers = lab_helpers(self.lab_name)
            if machines == 0 and self._link_count() == 0 and not helpers:
                return
            if not retried or machines == 0:
                # one forced second attempt before we give up
                retried = True
                if helpers:
                    self._remove_fault_helpers()
                try:
                    self._instance.undeploy_lab(lab_name=self.lab_name)
                except Exception as exc:  # noqa: BLE001 - log retry undeploy error and keep polling
                    log_error_event(
                        "lab_undeploy_error",
                        f"Could not re-undeploy lab {self.lab_name}: {exc}",
                        lab_name=self.lab_name,
                    )
            time.sleep(2.0)
        # `kathara wipe` would delete every lab on the host, including other
        # running sessions; point only at this lab's owning session.
        log_warning_event(
            "lab_undeploy_leaked",
            f"Lab {self.lab_name} still has "
            f"{len(self._machine_containers())} container(s), "
            f"{self._link_count()} collision domain(s) and "
            f"{len(lab_helpers(self.lab_name))} helper(s) after undeploy. It is "
            "leaked and keeps consuming resources. Clean it up with "
            "`nika session close <session_id>` for the session that owns it.",
            lab_name=self.lab_name,
        )
        raise RuntimeError(f"Lab {self.lab_name} still has resources after undeploy")

    def _lab_present(self) -> bool:
        """Return whether the lab has machines; raise on API errors."""
        tmp_lab = self._instance.get_lab_from_api(lab_name=self.lab_name)
        if tmp_lab is None:
            return False
        return bool(tmp_lab.machines)

    def exists(self) -> bool:
        try:
            return self._lab_present()
        except Exception:  # noqa: BLE001 - keep teardown reachable when inventory is unreadable
            # ``destroy()`` removes only resources labelled for this lab.
            return True

    def inspect(self) -> list[dict[str, Any]]:
        return list_lab_containers(lab_name=self.lab_name)

    def list_nodes(self) -> list[str]:
        """Return machines that have a container now (live, not the lab file)."""
        # Docker exposes labels directly, Kubernetes pods on their metadata.
        names = {
            (getattr(machine, "metadata", machine).labels or {}).get("name")
            for machine in self._machine_containers()
        }
        return sorted(name for name in names if name)

    def exec(self, node: str, cmd: str, *, timeout: float = 10.0) -> str:
        return self._shell.exec_via_shell(
            node,
            without_shell_history(cmd),
            self._exec_raw,
            preferred_shell=self._preferred_shell(node),
            timeout=timeout,
        )

    def get_container(self, node: str) -> Container:
        return get_machine_container(lab_name=self.lab_name, host_name=node)

    def pause(self, node: str) -> None:
        pause_container(self.get_container(node))

    def unpause(self, node: str) -> None:
        unpause_container(self.get_container(node))

    def get_connected_devices(self, node: str) -> list[str]:
        links = next(self._instance.get_links_stats(lab_name=self.lab_name))
        return link_neighbors(links.values(), node)

    def drop_boot_sources(self) -> None:
        # Kathara extracts each node's lab files to /hostlab and copies them
        # into place at boot. Nothing reads them afterwards, and the copies
        # are the pristine baseline a fault could be diffed against.
        def _drop(node: str) -> None:
            try:
                self.exec(node, "rm -rf /hostlab", timeout=30)
            except Exception as exc:  # noqa: BLE001 - report and keep going
                log_warning_event(
                    "lab_boot_sources_kept",
                    f"Could not remove /hostlab on {node}: {exc}",
                    lab_name=self.lab_name,
                    node=node,
                    error=str(exc),
                )

        bounded_parallel_map(_drop, self.list_nodes())

    def list_dhcp_client_nodes(self) -> list[str]:
        """Return nodes explicitly declared as DHCP clients."""
        inventory = MachineInventory(self._net_env.machine_identities)
        if self._net_env.lab and self._net_env.lab.machines:
            inventory.validate(set(self._net_env.lab.machines))
        return inventory.names_for_capability("dhcp_client")
