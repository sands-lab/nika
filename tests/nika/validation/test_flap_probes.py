from types import SimpleNamespace

import pytest

from nika.runtime.spec import LabSpec, LinkSpec, NodeIdentity, NodeRole
from nika.validation.symptom.flap_probes import _direct_peer_probe

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("capabilities", "next_hop", "expected"),
    [
        (("linux",), "", ("eth1", "192.0.2.1")),
        (("linux",), "via 192.0.2.254 ", None),
        (("linux", "srl"), "", None),
    ],
)
def test_flap_peer_requires_a_kernel_probe_path(capabilities, next_hop, expected):
    spec = LabSpec(
        name="test",
        links=[
            LinkSpec(("edge:eth1", "peer:eth4")),
            LinkSpec(("edge:eth2", "other:eth0")),
        ],
    )
    env = SimpleNamespace(
        backend="containerlab",
        get_lab_spec=lambda: spec,
        machine_identities={"edge": NodeIdentity(NodeRole.ROUTER, capabilities)},
    )
    params = SimpleNamespace(host_name="edge", intf_name="eth0")

    def exec_in_lab(node, command, *, timeout):
        if node == "peer" and "dev eth4 " in command:
            return "192.0.2.1/31\n"
        if node == "edge":
            return f"192.0.2.1 {next_hop}dev eth1 src 192.0.2.0\n"
        return ""

    problem = SimpleNamespace(net_env=env, runtime=SimpleNamespace(exec=exec_in_lab))
    assert _direct_peer_probe(problem, params) == expected
