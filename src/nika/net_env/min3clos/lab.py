"""Containerlab min 3-node CLOS fabric (clos01) on Nokia SR Linux or SONiC."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from typing import ClassVar

import yaml

from nika.config import clab_workdir
from nika.net_env.base import LinkTargets, ProbePath
from nika.net_env.utils.containerlab.base import (
    LINUX_CMD,
    LINUX_IMAGE,
    ContainerlabNetworkEnv,
)
from nika.net_env.utils.nokia_srlinux.common import gnmi_ready, wait_for_gnmi
from nika.net_env.utils.sonic.deploy import SonicDeployMixin
from nika.net_env.utils.sonic.render import (
    SonicRouter,
    translate_frr_design,
)
from nika.net_env.utils.sonic.render import (
    clab_kind as sonic_clab_kind,
)
from nika.net_env.utils.sonic.render import (
    write_node_files as write_sonic_node_files,
)
from nika.platforms.sonic.common import IMAGE as SONIC_IMAGE
from nika.platforms.sonic.common import KIND as SONIC_KIND
from nika.platforms.sonic.common import sonic_port
from nika.platforms.srlinux.common import SRL_IMAGE
from nika.runtime.containerlab import render_topology
from nika.runtime.containerlab.parse import parse_clab_topology
from nika.runtime.spec import LabSpec


class ContainerlabMin3Clos(SonicDeployMixin, ContainerlabNetworkEnv):
    ROUTING_PARAMETER_KINDS = frozenset({"bgp_exports"})
    ROUTING_MODELS = frozenset({"srl-bgp"})
    # ref: https://containerlab.dev/lab-examples/min-clos/
    LAB_NAME = "min3clos"
    LINK_TARGETS = LinkTargets(canonical_flap_only=True)
    PROBE_PEERS = {
        "client_1_1": "client_2_1",
        "client_2_1": "client_1_1",
    }
    TOPO_LEVEL = "easy"
    DESC = "3-node CLOS fabric with Nokia SR Linux (Containerlab min-clos / clos01)."
    ROUTERS: ClassVar[tuple[str, ...]] = ("leaf1", "leaf2", "spine")
    PINGMESH_HTTP_PATHS: ClassVar[dict[str, str]] = {
        "client2": "/static/index.html?kb=1"
    }
    GNMI_WAIT_TIMEOUT_SEC: ClassVar[int] = 300

    def __init__(
        self,
        *,
        backend: str = "containerlab",
        routing_model=None,
        routing_parameters=None,
        device_profile: str | None = None,
        **kwargs,
    ):
        from nika.runtime.spec import MachineInventory, NodeRole

        super().__init__(backend=backend, **kwargs)
        self.device_profile = device_profile or "nokia_srlinux"
        if self.device_profile not in {"nokia_srlinux", "sonic"}:
            raise ValueError(
                f"min3clos supports device_profile nokia_srlinux or sonic, "
                f"not {self.device_profile!r}"
            )
        self.sonic = self.device_profile == "sonic"
        if self.sonic:
            if routing_model is not None or routing_parameters is not None:
                raise ValueError(
                    "min3clos on SONiC has no routing model for solved parameters"
                )
            # Batfish analyzes the deployed SONiC files; no parameters bind.
            self.ROUTING_MODELS = frozenset({"sonic"})
            self.desc = (
                "3-node CLOS fabric with SONiC (Containerlab min-clos / clos01)."
            )
        self.routing_model = routing_model
        self.routing_documents = None
        if routing_model == "srl-bgp":
            from nika.net_env.synthesis.srl import apply_srl_exports, bgp_sketch

            documents = {
                path.stem: yaml.safe_load(path.read_text())
                for path in (self.lab_dir / "configs").glob("*.yaml")
            }
            self.routing_documents = bgp_sketch(documents, self.bgp_origin_prefixes())
            if routing_parameters is not None:
                self.routing_documents = apply_srl_exports(
                    self.routing_documents, routing_parameters
                )
        elif routing_parameters is not None:
            raise ValueError(
                "SR Linux parameters require the declared srl-bgp routing model"
            )
        from nika.net_env.min3clos.contract import build_min3clos_contract

        self.validation_contract = build_min3clos_contract(self.LAB_NAME)
        for name in self.ROUTERS:
            caps = (
                ("linux", "sonic", "bgp")
                if self.sonic
                else ("linux", "srl", "nokia_srlinux", "bgp")
            )
            self.declare_machine(name, role=NodeRole.ROUTER, capabilities=caps)
        for name in ("client1", "client2"):
            self.declare_machine(
                name,
                role=NodeRole.SERVICE if name == "client2" else NodeRole.HOST,
                service_type="web" if name == "client2" else None,
                # client1 is a server in a leaf's rack, which the operator monitors.
                capabilities=("linux",)
                if name == "client2"
                else ("linux", "node_metrics"),
                reachability_target=True,
            )

        inventory = MachineInventory(self.machine_identities)
        self.hosts = inventory.names_for_role(NodeRole.HOST)
        self.routers = inventory.names_for_role(NodeRole.ROUTER)
        self.servers = inventory.services()

    def topology_replacements(self, lab_name: str) -> dict[str, str]:
        from nika.net_env.utils.containerlab.mgmt_subnet import (
            mgmt_ipv4_address,
            mgmt_ipv4_subnet,
            mgmt_ipv6_address,
            mgmt_ipv6_subnet,
        )

        hosts = (
            ("leaf1", 2),
            ("leaf2", 3),
            ("spine", 4),
            ("client1", 5),
            ("client2", 6),
        )
        replacements = {
            "__MGMT_IPV4_SUBNET__": mgmt_ipv4_subnet(lab_name),
            "__MGMT_IPV6_SUBNET__": mgmt_ipv6_subnet(lab_name),
            "__SRL_IMAGE__": SRL_IMAGE,
            "__LINUX_IMAGE__": LINUX_IMAGE,
            "__LINUX_CMD__": LINUX_CMD,
            "__SRL_ROUTERS__": ""
            if self.sonic
            else " ".join(f'"{name}"' for name in self.ROUTERS),
        }
        for name, index in hosts:
            replacements[f"__MGMT_IP_{name.upper()}__"] = mgmt_ipv4_address(
                lab_name, index
            )
            replacements[f"__MGMT_IPV6_{name.upper()}__"] = mgmt_ipv6_address(
                lab_name, index
            )
        return replacements

    def bgp_origin_prefixes(self):
        # Original client-facing /31 prefixes; no change to node/interface roles.
        return {"10.0.0.24/31": "leaf1", "10.0.0.26/31": "leaf2"}

    def _mgmt_ipv4_for_srl(self) -> dict[str, str]:
        from nika.net_env.utils.containerlab.mgmt_subnet import mgmt_ipv4_address

        lab_name = self.name or self.LAB_NAME
        return {
            name: mgmt_ipv4_address(lab_name, index)
            for name, index in (("leaf1", 2), ("leaf2", 3), ("spine", 4))
        }

    def prepare_runtime_files(self) -> None:
        if self.topology_file is not None:
            return
        lab_name = self.name
        if not lab_name:
            raise ValueError("Lab name is required before deploy.")
        self.runtime_workdir = clab_workdir(lab_name)

        self.topology_file = self.runtime_workdir / f"{self.LAB_NAME}.clab.yml"
        render_topology(
            self.topology_template(),
            lab_name=lab_name,
            output_path=self.topology_file,
            replacements=self.topology_replacements(lab_name),
        )
        if self.sonic:
            self._convert_topology_to_sonic()

        configs_src = self.lab_dir / "configs"
        configs_dst = self.runtime_workdir / "configs"
        if configs_dst.exists():
            shutil.rmtree(configs_dst)
        shutil.copytree(configs_src, configs_dst)
        if self.routing_documents is not None:
            for node, document in self.routing_documents.items():
                (configs_dst / f"{node}.yaml").write_text(
                    yaml.safe_dump(document, sort_keys=False)
                )

        setup_template = self.lab_dir / "setup.sh.tmpl"
        setup_dst = self.runtime_workdir / "setup.sh"
        render_topology(
            setup_template,
            lab_name=lab_name,
            output_path=setup_dst,
            replacements=self.topology_replacements(lab_name),
        )
        setup_dst.chmod(0o755)
        if self.sonic:
            for router in self.sonic_routers.values():
                write_sonic_node_files(configs_dst, router)

    @property
    def sonic_routers(self) -> dict[str, SonicRouter]:
        def rename(iface: str) -> str:
            return "Loopback0" if iface == "lo" else sonic_port(iface)

        return {
            name: translate_frr_design(
                name,
                (self.lab_dir / "configs" / "sonic" / f"{name}.conf").read_text(),
                rename,
            )
            for name in self.ROUTERS
        }

    def _convert_topology_to_sonic(self) -> None:
        if self.topology_file is None:
            raise RuntimeError("Missing Containerlab topology")
        document = yaml.safe_load(self.topology_file.read_text())
        self.topology_file.write_text(
            yaml.safe_dump(self._sonic_document(document), sort_keys=False)
        )

    def _sonic_document(self, document: dict) -> dict:
        """Run the template's routers as SONiC, with SR Linux port ``e1-N`` as ``ethN``."""
        topology = document["topology"]
        del topology["kinds"]["nokia_srlinux"]
        topology["kinds"][SONIC_KIND] = sonic_clab_kind()
        for name in self.ROUTERS:
            node = topology["nodes"][name]
            node["kind"] = SONIC_KIND
            node.pop("type", None)
        for link in topology["links"]:
            link["endpoints"] = [
                re.sub(r":e1-(\d+)$", r":eth\1", endpoint)
                for endpoint in link["endpoints"]
            ]
        return document

    def get_lab_spec(self) -> LabSpec:
        if not self.sonic:
            return super().get_lab_spec()
        document = self._sonic_document(
            yaml.safe_load(self.topology_template().read_text())
        )
        with tempfile.NamedTemporaryFile("w", suffix=".clab.yml") as handle:
            yaml.safe_dump(document, handle, sort_keys=False)
            handle.flush()
            spec = parse_clab_topology(handle.name)
        spec.name = self.name or self.LAB_NAME
        return spec

    def _collect_lab_images(self) -> set[str]:
        router_image = SONIC_IMAGE if self.sonic else SRL_IMAGE
        return {LINUX_IMAGE, router_image}

    def _gnmi_ready(self, mgmt_ipv4: str) -> bool:
        return gnmi_ready(mgmt_ipv4)

    def _wait_for_gnmi(self) -> None:
        wait_for_gnmi(
            self._mgmt_ipv4_for_srl().values(),
            timeout_sec=self.GNMI_WAIT_TIMEOUT_SEC,
        )

    def _run_setup(self) -> None:
        self.prepare_runtime_files()
        if self.runtime_workdir is None:
            raise ValueError("runtime_workdir is required for setup.")
        setup_script = self.runtime_workdir / "setup.sh"
        if not setup_script.is_file():
            raise FileNotFoundError(f"Missing setup script: {setup_script}")
        result = subprocess.run(
            ["bash", str(setup_script)],
            cwd=str(self.runtime_workdir),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"min3clos setup.sh failed (exit {result.returncode}):\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        # PingMesh starts before the normal, idempotent workload launch.
        if "pingmesh" in self.metadata.get("telemetry", {}).get("kinds", {}):
            from nika.probes.network import http_ok
            from nika.utils.polling import wait_until

            workload = self.business_workload()
            if workload is not None:
                self.start_traffic_programs(workload.services_only())
            runtime = self.get_runtime()
            for node, path in self.PINGMESH_HTTP_PATHS.items():
                url = f"http://127.0.0.1{path}"
                if not wait_until(
                    lambda node=node, url=url: http_ok(runtime, node, url), 30
                ):
                    raise RuntimeError(f"HTTP service on {node} did not serve {path}")

    def link_probe_target(self, ctx):
        from nika.net_env.min3clos.workload import CLIENT_IP
        from nika.net_env.targets import CARRIER_FLAP_UP_SEC
        from nika.topology.inventory import topology_for_targets

        # Only the client-facing port recovers between flap cycles.
        observer, peer = ctx.rng.sample(sorted(CLIENT_IP), 2)
        leaf, port = next(
            end.split(":", 1)
            for link in topology_for_targets(self)
            if f"{observer}:eth1" in link
            for end in link
            if end.startswith("leaf")
        )
        return {
            "host_name": leaf,
            "intf_name": port,
            "up_time": CARRIER_FLAP_UP_SEC,
            "probe_dst_ip": CLIENT_IP[peer],
            "observer_device": observer,
        }

    def link_attachment_target(self, ctx, *, detach):
        from nika.net_env.targets import choice_interface

        host = ctx.host0 if detach else ctx.router0
        return {
            "host_name": host,
            "intf_name": choice_interface(ctx.rng, self, host, ctx.backend),
        }

    def target_roles(self) -> dict[str, list[str]]:
        roles = super().target_roles()
        endpoints = sorted({*roles["hosts"], *roles["web"]})
        clients = [h for h in endpoints if "client" in h] or endpoints
        return {
            **roles,
            "hosts": clients,
            "host1_pool": clients,
            "attacker_pool": clients,
            "routers": [r for r in roles["routers"] if "leaf" in r] or roles["routers"],
            "web": roles["web"],
            "l2_endpoints": clients,
            # SONiC leaves announce no network statement that could go missing.
            "bgp_originators": [] if self.sonic else roles["bgp_originators"],
        }

    def business_workload(self):
        from nika.net_env.min3clos.workload import build_workload

        if self.sonic:
            # SR Linux port ``e1-N`` runs as container interface ``ethN``.
            return build_workload(lambda port: port.replace("e1-", "eth"))
        return build_workload()

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", **deploy_kwargs) -> ProbePath:
        from nika.net_env.min3clos.workload import CLIENT1_TO_CLIENT2, CLIENT_IP

        # A fault on either client probes toward the other one across the fabric.
        src = deploy_kwargs.get("probe_source")
        src = src if src in CLIENT_IP else "client1"
        (peer,) = set(CLIENT_IP) - {src}
        leaf = CLIENT1_TO_CLIENT2[1 if src == "client1" else -1][0]
        return ProbePath(
            src_host=src,
            dst_ip=CLIENT_IP[peer],
            http_url=None,
            control_plane_host=leaf,
            peer_host=peer,
        )

    def startup_verify_lab(self) -> dict:
        from nika.net_env.min3clos.verify import verify_min3clos_lab_startup

        return verify_min3clos_lab_startup(
            self.get_runtime(), scenario_name=self.LAB_NAME, sonic=self.sonic
        )

    def verify_lab(self) -> dict:
        from nika.net_env.min3clos.verify import verify_min3clos_lab

        return verify_min3clos_lab(
            self.get_runtime(), scenario_name=self.LAB_NAME, sonic=self.sonic
        )
