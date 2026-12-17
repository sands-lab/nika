import pytest
from Kathara.model.Lab import Lab

from nika.net_env.base import NetworkEnvBase
from nika.net_env.isp.kathara.lab import Isp
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.runtime.spec import MachineInventory, NodeIdentity, NodeRole

pytestmark = pytest.mark.unit


def test_brief_lists_every_shared_segment_endpoint() -> None:
    env = NetworkEnvBase()
    env.lab = Lab("shared-segment")
    for name in ("controller", "worker1", "worker2", "client"):
        env.lab.new_machine(name, image="example/image")
        env.declare_machine(name, role=NodeRole.HOST)
        env.lab.connect_machine_to_link(name, "A")
    topology = env.get_info().split("Topology: ")[1]
    assert topology.count("(") == 1
    assert all(
        f"{name}:eth0" in topology
        for name in ("controller", "worker1", "worker2", "client")
    )


def test_machine_classification_uses_declared_identity_only() -> None:
    env = NetworkEnvBase()
    env.lab = Lab("explicit-identities")
    env.lab.new_machine("edge", image="vendor/unrelated-image")
    env.lab.new_machine("probe", image="vendor/another-image")
    env.declare_machine(
        "edge",
        role=NodeRole.ROUTER,
        capabilities=("frr", "linux"),
    )
    initial = env.metadata["machine_identities"]
    env.declare_machine(
        "probe",
        role=NodeRole.HOST,
        capabilities=("linux",),
        reachability_target=True,
    )

    env.load_machines()

    assert list(initial) == ["edge"]
    assert env.metadata["machine_identities"] == env.machine_inventory.to_dict()
    assert env.routers == ["edge"]
    assert env.hosts == ["probe"]
    assert env.machine_inventory.reachability_targets() == ["probe"]


def test_load_machines_rejects_undeclared_machine() -> None:
    env = NetworkEnvBase()
    env.lab = Lab("missing-identity")
    env.lab.new_machine("mystery", image=nika_image("base"))

    with pytest.raises(ValueError, match=r"missing=\['mystery'\]"):
        env.load_machines()


def test_machine_inventory_round_trip() -> None:
    expected = MachineInventory(
        {
            "cache": NodeIdentity(
                role=NodeRole.INFRASTRUCTURE,
                capabilities=("rpki", "rtr"),
            )
        }
    )
    assert MachineInventory.from_dict(expected.to_dict()) == expected


def test_service_identity_requires_service_type() -> None:
    with pytest.raises(ValueError, match="requires service_type"):
        NodeIdentity(role=NodeRole.SERVICE)


def test_isp_routinator_is_infrastructure_not_reachability_target() -> None:
    env = Isp(topo="abilene", igp="ospf", bgp_mode="ebgp", rpki=True)
    env.load_machines()

    identity = env.machine_inventory.nodes["routinator"]
    assert identity.role is NodeRole.INFRASTRUCTURE
    assert {"rpki", "rtr"}.issubset(identity.capabilities)
    assert "routinator" not in env.machine_inventory.reachability_targets()


def test_min3clos_declares_running_web_service() -> None:
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.workflows.benchmark.inject_resolve import TargetInventory

    env = load_offline_net_env("min3clos", "s")
    brief = env.get_info()
    assert "PCs: client1" in brief
    assert "Web Servers: client2" in brief
    TargetInventory.from_deployment("min3clos", "s", net_env=env)
    assert env.servers["web"] == ["client2"]
    assert env.target_roles()["hosts"] == ["client1", "client2"]
    assert env.target_roles()["web"] == ["client2"]


def test_resolve_node_prefers_matching_fallback() -> None:
    inventory = MachineInventory(
        {
            "collector": NodeIdentity(
                role=NodeRole.INFRASTRUCTURE, capabilities=("telemetry",)
            ),
            "telemetry_collector": NodeIdentity(
                role=NodeRole.INFRASTRUCTURE, capabilities=("telemetry",)
            ),
        }
    )
    assert (
        inventory.resolve_node(
            role=NodeRole.INFRASTRUCTURE,
            capability="telemetry",
            fallback="telemetry_collector",
        )
        == "telemetry_collector"
    )
    assert (
        inventory.resolve_node(
            role=NodeRole.INFRASTRUCTURE,
            capability="telemetry",
            fallback="nonexistent",
        )
        == "collector"
    )


def test_strenum_yaml_serialization_emits_plain_str() -> None:
    import yaml

    from nika.net_env.deploy_options import DeployOptions
    from nika.net_env.scenario import NetEnvSpec
    from nika.platforms.spec import Backend

    spec = NetEnvSpec(
        lab_name="demo",
        module="demo",
        class_name="Demo",
        tags=(),
        supported_backends=("kathara", "containerlab"),
    )
    resolved = spec.resolve_backend(backend=Backend.KATHARA)
    assert resolved == "kathara"
    assert type(resolved) is str

    kwargs = DeployOptions(backend="kathara", device_profile="frr").to_start_kwargs()
    assert type(kwargs["backend"]) is str
    assert type(kwargs["device_profile"]) is str
    dumped = yaml.safe_dump(kwargs)
    assert "backend: kathara" in dumped
    assert "device_profile: frr" in dumped
