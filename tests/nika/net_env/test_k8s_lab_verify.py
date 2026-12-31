from __future__ import annotations

import json
import re
import shlex
import time

import pytest

from nika.net_env.k8s_lab.lab import K8sFatTreeBGP
from nika.net_env.llmd_lab.lab import LLMDInferenceCluster
from nika.net_env.utils.k8s_workload_cache import K3S_NODE_IMAGE
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.service.kathara.base_api import KatharaBaseAPI
from tests.support.integration_base import SharedSessionTestCase
from tests.support.net_env import ready_node_count


@pytest.mark.unit
@pytest.mark.parametrize("lab", [K8sFatTreeBGP, LLMDInferenceCluster])
def test_k3s_nodes_start_after_network_setup(lab):
    env = lab()
    assert "client" in env.hosts
    assert "controller" in env.kubernetes_nodes
    for node in env.kubernetes_nodes:
        machine = env.lab.machines[node]
        assert machine.is_privileged(), node
        if node == "controller" or lab is LLMDInferenceCluster:
            assert machine.is_bridged(), node
        assert machine.get_image() == K3S_NODE_IMAGE
        assert machine.meta.get("entrypoint") == "/bin/sh"
        args = str(machine.meta.get("args") or "")
        assert "/var/run/net-ready" in args
        assert "exec /bin/k3s" in args
        if node == "controller":
            assert "server --disable" in args
        else:
            assert "k3s agent" in args


@pytest.mark.unit
def test_llmd_web_service_is_available_for_http_faults():
    env = LLMDInferenceCluster()
    assert "web" in (env.servers or {}).get("web", [])
    assert env.lab.machines["web"].get_image() == nika_image("base")


@pytest.mark.unit
class K8sLabUnitTest:
    def test_router_inventory_and_brief_distinguish_static_routes(self) -> None:
        inst = K8sFatTreeBGP()
        assert not inst.lab.machines["as2r1"].is_bridged()
        expected_routers = {
            "leaf_1_1",
            "leaf_1_2",
            "spine_1_1",
            "spine_1_2",
            "spine_2_1",
            "spine_2_2",
            "leaf_2_1",
            "leaf_2_2",
            "core_1_1",
            "core_1_2",
            "dc_exit",
            "as1r1",
            "as2r1",
        }

        assert set(inst.routers) == expected_routers

        info = inst.get_info()
        frr_line = next(
            line for line in info.splitlines() if line.startswith("Routers (FRR")
        )
        assert "dc_exit" not in frr_line
        assert "Routers (Linux, static routes): dc_exit" in info


@pytest.mark.usefixtures("require_privileged_lab")
@pytest.mark.integration
class K8sLabIntegrationTest(SharedSessionTestCase):
    """End-to-end checks for k8s_lab after deploy and controller.startup."""

    SCENARIO = K8sFatTreeBGP.LAB_NAME
    _READY_TIMEOUT_SEC = 900
    _api: KatharaBaseAPI

    @pytest.fixture(scope="class", autouse=True)
    def _setup_after_shared(self, _shared_session) -> None:
        """Wait for k3s/apps after SharedSessionMixin starts the lab."""
        cls = type(self)
        cls._api = KatharaBaseAPI(lab_name=cls._lab_name())
        cls._wait_until_ready()

    @classmethod
    def _lab_name(cls) -> str:
        from nika.utils.session_store import SessionStore

        return SessionStore().get_session(cls.session_id)["lab_name"]

    @classmethod
    def _exec(cls, host: str, command: str, timeout: float = 120) -> str:
        return cls._api.exec_cmd(host, command, timeout=timeout)

    @classmethod
    def _wait_until_ready(cls) -> None:
        """Poll until k3s, ingress, and sample apps are serving traffic."""
        deadline = time.time() + cls._READY_TIMEOUT_SEC
        last_error = "timeout"
        while time.time() < deadline:
            try:
                nodes = cls._exec(
                    "controller", "kubectl get nodes --no-headers", timeout=60
                )
                ready_nodes = ready_node_count(nodes)
                if ready_nodes < 6:
                    last_error = f"k3s nodes not ready ({ready_nodes}/6)"
                    time.sleep(15)
                    continue
                ingress = cls._exec(
                    "controller",
                    "kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath={.status.loadBalancer.ingress[0].ip}",
                    timeout=60,
                ).strip()
                if not ingress.startswith("101."):
                    last_error = f"ingress VIP missing (got {ingress!r})"
                    time.sleep(15)
                    continue
                code = cls._exec(
                    "client",
                    "curl -s -o /dev/null -w '%{http_code}' http://datacenter.com/word",
                    timeout=60,
                ).strip()
                if code != "200":
                    last_error = f"word app HTTP {code!r}"
                    time.sleep(15)
                    continue
                return
            except Exception as exc:
                last_error = str(exc)
                time.sleep(15)
        raise TimeoutError(
            f"k8s_lab not ready within {cls._READY_TIMEOUT_SEC}s: {last_error}"
        )

    def test_bgp_spine_neighbors_up(self) -> None:
        """Pod-1 leaf routers must peer with spine routers (AS 64514)."""
        output = self._exec("leaf_1_1", "vtysh -c 'show bgp summary'")

        assert "64514" in output

        assert re.search("eth[01]\\s+4\\s+64514\\s+\\d+\\s+\\d+\\s+\\d+", output)

    def test_metallb_route_on_leaf(self) -> None:
        """MetalLB VIP must be reachable in the leaf routing table via BGP."""
        output = self._exec("leaf_1_1", "vtysh -c 'show ip route'")

        assert re.search("101\\.0\\.0\\.1/32", output)

    def test_k3s_cluster_ready(self) -> None:
        """All six k3s nodes must report Ready."""
        output = self._exec("controller", "kubectl get nodes --no-headers")

        assert ready_node_count(output) == 6, output

    def test_ingress_loadbalancer_vip(self) -> None:
        """Ingress controller must receive a MetalLB IP in 101.0.0.0/8."""
        output = self._exec(
            "controller", "kubectl get svc -n ingress-nginx ingress-nginx-controller"
        )

        assert re.search("101\\.\\d+\\.\\d+\\.\\d+", output)

    def test_cross_leaf_reachability(self) -> None:
        """Controller (leaf_1_1) must reach worker3 (leaf_1_2)."""
        output = self._exec("controller", "ping -c 3 201.2.1.2")

        assert "3 packets received" in output

    def test_client_reaches_controller(self) -> None:
        """External client must reach the k3s controller host IP."""
        output = self._exec("client", "ping -c 3 201.1.1.2")

        assert "3 received" in output

    def test_client_word_app_http(self) -> None:
        """Client must reach the word app through ingress."""
        code = self._exec(
            "client",
            "curl -s -o /dev/null -w '%{http_code}' http://datacenter.com/word",
        ).strip()

        assert code == "200"

    def test_client_weather_app_http(self) -> None:
        """Client must reach the weather app through ingress."""
        code = self._exec(
            "client",
            "curl -s -o /dev/null -w '%{http_code}' 'http://datacenter.com/weather?location=London'",
        ).strip()

        assert code == "200"
        body = self._exec(
            "client", "curl -s 'http://datacenter.com/weather?location=London'"
        )

        assert "London" in body

    def test_ingress_reachable_after_cross_leaf_rescheduling(self) -> None:
        """Local ingress endpoints must advertise and serve the VIP on both leaves."""
        deployment = "deployment/ingress-nginx-controller -n ingress-nginx"
        selector = json.loads(
            self._exec(
                "controller",
                f"kubectl get {deployment} -o jsonpath='{{.spec.template.spec.nodeSelector}}'",
            )
        )
        original_host = selector.get("kubernetes.io/hostname")
        try:
            for node in ("worker1", "worker3"):
                patch = {
                    "spec": {
                        "template": {
                            "spec": {"nodeSelector": {"kubernetes.io/hostname": node}}
                        }
                    }
                }
                self._exec(
                    "controller",
                    f"kubectl patch {deployment} --type merge -p {shlex.quote(json.dumps(patch))}",
                )
                rollout = self._exec(
                    "controller", f"kubectl rollout status {deployment} --timeout=90s"
                )
                assert "successfully rolled out" in rollout, rollout
                pods = json.loads(
                    self._exec(
                        "controller",
                        "kubectl get pods -n ingress-nginx -l app.kubernetes.io/component=controller -o json",
                    )
                )["items"]
                assert {
                    pod["spec"]["nodeName"]
                    for pod in pods
                    if not pod["metadata"].get("deletionTimestamp")
                } == {node}
                for path in ("word", "weather?location=London"):
                    output = self._exec(
                        "client",
                        "curl -fsS --retry 10 --retry-all-errors --retry-delay 2 "
                        f"--max-time 5 -o /dev/null 'http://datacenter.com/{path}'; echo NIKA_CURL_EXIT:$?",
                    )
                    assert "NIKA_CURL_EXIT:0" in output, (node, path, output)
        finally:
            patch = {
                "spec": {
                    "template": {
                        "spec": {
                            "nodeSelector": {"kubernetes.io/hostname": original_host}
                        }
                    }
                }
            }
            self._exec(
                "controller",
                f"kubectl patch {deployment} --type merge -p {shlex.quote(json.dumps(patch))}",
            )
