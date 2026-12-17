"""Benchmark variant selectors agree with the scenario registry without starting labs."""

import pytest

from nika.net_env import BackendEnvBinding, NetEnvSpec
from nika.net_env.net_env_pool import list_all_net_envs

pytestmark = pytest.mark.contract


def test_oversized_sndlib_graph_excludes_containerlab_default() -> None:
    spec = list_all_net_envs()["isp_brain"]
    assert "containerlab" in spec.supported_backends
    assert {
        options["backend"] for options in spec.benchmark_variants(None, []) if options
    } == {"kathara"}


def test_unregistered_scenario_uses_only_declared_backend_profiles() -> None:
    binding = BackendEnvBinding("example.containerlab", "Lab")
    spec = NetEnvSpec(
        lab_name="example",
        module="example.lab",
        class_name="Lab",
        tags=(),
        supported_backends=("kathara", "containerlab"),
        backend_bindings={"containerlab": binding},
        device_profiles={"native": BackendEnvBinding("example.native", "Lab")},
        containerlab_device_profiles=("default", "second"),
        topo_size="s",
    )
    assert list(spec.benchmark_variants(None, ["native"])) == [
        None,
        {"device_profile": "native"},
        {"backend": "containerlab", "device_profile": "default"},
        {"backend": "containerlab", "device_profile": "second"},
    ]


def test_containerlab_only_scenario_keeps_implicit_default() -> None:
    spec = NetEnvSpec(
        lab_name="example",
        module="example.lab",
        class_name="Lab",
        tags=(),
        supported_backends=("containerlab",),
    )
    assert list(spec.benchmark_variants(None, [])) == [None]
