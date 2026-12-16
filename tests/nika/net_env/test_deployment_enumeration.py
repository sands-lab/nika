"""Deployment selectors agree with the scenario registry without starting labs."""

import subprocess
import sys

import pytest

from nika.net_env import BackendEnvBinding, NetEnvSpec
from nika.net_env.deployments import DeploymentVariant, enumerate_deployments
from nika.net_env.isp.profiles import default_device_profile
from nika.net_env.net_env_pool import (
    list_all_net_envs,
    resolve_scenario_topo_size,
    scenario_device_profile_sizes,
    scenario_requires_topo_size,
)

pytestmark = pytest.mark.contract


def test_discovered_deployments_match_scenario_contracts() -> None:
    specs = list_all_net_envs()
    assert specs
    for name, spec in specs.items():
        variants = enumerate_deployments(spec)
        assert variants and len(variants) == len(set(variants)), name
        sizes = spec.topo_size if scenario_requires_topo_size(name) else [None]
        assert all(
            v.backend in spec.supported_backends and v.topo_size in sizes
            for v in variants
        ), name
        for variant in variants:
            assert variant.lab_name == name
            assert (
                resolve_scenario_topo_size(name, variant.topo_size) == variant.topo_size
            )
            binding = (spec.backend_bindings or {}).get(
                variant.backend, BackendEnvBinding(spec.module, spec.class_name)
            )
            assert spec.binding_for(variant.backend) == binding
        for size in sizes:
            for backend in spec.supported_backends:
                profiles = {
                    v.device_profile
                    for v in variants
                    if v.backend == backend and v.topo_size == size
                }
                if backend == "kathara":
                    expected = {
                        profile
                        for profile in spec.device_profiles or {}
                        if not (allowed := scenario_device_profile_sizes(name, profile))
                        or size in allowed
                    }
                    assert profiles == {None, *expected}, (name, size)
                elif backend == "containerlab":
                    expected = set(spec.containerlab_device_profiles)
                    if not expected:
                        expected = {
                            options["device_profile"]
                            for options in spec.benchmark_variants(None, [])
                            if options and options.get("backend") == backend
                        }
                        profiles = {
                            p or default_device_profile(backend) for p in profiles
                        }
                    assert profiles == expected, name
                else:
                    assert profiles == {None}, name


def test_oversized_sndlib_graph_excludes_containerlab_default() -> None:
    spec = list_all_net_envs()["isp_brain"]
    assert "containerlab" in spec.supported_backends
    assert (
        {v.backend for v in enumerate_deployments(spec)}
        == {
            options["backend"]
            for options in spec.benchmark_variants(None, [])
            if options
        }
        == {"kathara"}
    )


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
    assert enumerate_deployments(spec) == (
        DeploymentVariant("example", None, "kathara", None),
        DeploymentVariant("example", None, "kathara", "native"),
        DeploymentVariant("example", None, "containerlab", "default"),
        DeploymentVariant("example", None, "containerlab", "second"),
    )


def test_containerlab_only_scenario_keeps_implicit_default() -> None:
    spec = NetEnvSpec(
        lab_name="example",
        module="example.lab",
        class_name="Lab",
        tags=(),
        supported_backends=("containerlab",),
    )
    assert enumerate_deployments(spec) == (
        DeploymentVariant("example", None, "containerlab", None),
    )


def test_deployment_import_is_backend_free() -> None:
    probe = """
import sys
import nika.net_env.deployments
forbidden = ("docker", "Kathara", "kathara", "containerlab", "nika.workflows", "nika.agents",
             "nika.runtime.kathara", "nika.runtime.containerlab")
loaded = sorted(name for name in sys.modules
                if any(name == p or name.startswith(p + ".") for p in forbidden))
assert not loaded, loaded
"""
    subprocess.run([sys.executable, "-c", probe], check=True)
