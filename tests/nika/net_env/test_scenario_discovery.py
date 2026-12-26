"""A scenario package can declare a lab without loading its deployment code."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


def test_package_local_registration_and_duplicate_id(tmp_path):
    package = tmp_path / "net_env" / "example"
    package.mkdir(parents=True)
    (package / "scenario.py").write_text(
        """from nika.net_env import BackendEnvBinding, NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        lab_name="two_sites",
        module="nika.net_env.example.lab",
        class_name="Sites",
        supported_backends=("kathara", "containerlab"),
        backend_bindings={
            "containerlab": BackendEnvBinding("nika.net_env.example.clab", "ClabSites")
        },
        tags=("link",),
    ),
)
"""
    )
    # Discovery runs once per interpreter. No deployment package is installed here.
    check = """import sys
import nika
nika.__path__.append(sys.argv[1])
from nika.net_env.net_env_pool import list_all_net_envs, scenario_tags

spec = list_all_net_envs(backend="containerlab")["two_sites"]
assert scenario_tags("two_sites") == ["link"]
assert spec.binding_for("kathara").class_name == "Sites"
assert spec.binding_for("containerlab").class_name == "ClabSites"
from nika.failures import Failure, HostFailure, CustomProbes, FailureDomain, build_verify_result, interface_on
from nika.net_env import NetworkEnvBase, build_lab_verify_result
from nika.task import Task
assert not {"Kathara", "docker", "nika.workflows"}.intersection(sys.modules)
"""
    command = [sys.executable, "-c", check, str(tmp_path)]
    subprocess.run(command, check=True)

    duplicate = package.parent / "duplicate"
    duplicate.mkdir()
    (duplicate / "scenario.py").write_text(
        "from nika.net_env.example.scenario import SCENARIOS\n"
    )
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Duplicate scenario ID 'two_sites'" in result.stderr


def test_session_metadata_params_dropped_from_rebuilt_kwargs():
    from nika.runtime.factory import net_env_kwargs_for_session

    deploy_options = net_env_kwargs_for_session(
        {
            "scenario_name": "isp_abilene",
            "scenario_params": {
                "lab_name": "isp_abilene__abc",
                "backend": "kathara",
                "topo_size": "s",
                "topo": "abilene",
                "igp": "ospf",
            },
        }
    )
    assert deploy_options == {"igp": "ospf"}

    clos_kwargs = net_env_kwargs_for_session(
        {
            "scenario_name": "dc_clos",
            "scenario_params": {
                "lab_name": "dc_clos__abc",
                "backend": "kathara",
                "topo_size": "m",
            },
        }
    )
    assert clos_kwargs == {"topo_size": "m"}


def test_scenario_metadata_and_bindings_are_consistent():
    """Check declarations without importing backend packages or constructing labs."""
    from nika.net_env.net_env_pool import (
        list_all_net_envs,
        resolve_scenario_topo_size,
        scenario_default_topo_size,
        scenario_device_profile_sizes,
        scenario_requires_topo_size,
    )
    from nika.net_env.scenario import BackendEnvBinding

    specs = list_all_net_envs()
    assert specs and len({spec.lab_name for spec in specs.values()}) == len(specs)
    sizes = {"s", "m", "l"}
    classes = {}
    root = Path(__file__).resolve().parents[3]
    for name, spec in specs.items():
        assert name == spec.lab_name and name.strip() == name and name
        backends = set(spec.supported_backends)
        assert backends and backends <= {"kathara", "containerlab"}, name
        assert len(backends) == len(spec.supported_backends), name
        assert set(spec.backend_bindings or {}) <= backends, name

        size = spec.topo_size
        default = scenario_default_topo_size(name)
        if isinstance(size, list):
            assert size and set(size) <= sizes and len(set(size)) == len(size), name
            assert default is None or default in size, name
            assert scenario_requires_topo_size(name), name
        else:
            # Fixed scenarios may report a tier or a positive node count.
            assert (
                size is None
                or (isinstance(size, str) and size in sizes)
                or (type(size) is int and size > 0)
            ), (name, size)
            assert default is None and not scenario_requires_topo_size(name), name

        for binding in (
            BackendEnvBinding(spec.module, spec.class_name),
            *(spec.backend_bindings or {}).values(),
            *(spec.device_profiles or {}).values(),
        ):
            module = binding.module
            assert all(part.isidentifier() for part in module.split(".")), (
                name,
                binding,
            )
            if module not in classes:
                base = root / "src" if module.startswith("nika.") else root
                path = base.joinpath(*module.split("."))
                source = (
                    path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
                )
                assert source.is_file(), (name, binding)
                classes[module] = {
                    node.name
                    for node in ast.parse(source.read_text()).body
                    if isinstance(node, ast.ClassDef)
                }
            assert binding.class_name in classes[module], (name, binding)

        variant_sizes = spec.topo_size if scenario_requires_topo_size(name) else [None]
        for variant_size in variant_sizes:
            assert resolve_scenario_topo_size(name, variant_size) == variant_size
            native = [
                profile
                for profile in spec.device_profiles or {}
                if not (allowed := scenario_device_profile_sizes(name, profile))
                or variant_size in allowed
            ]
            variants = list(spec.benchmark_variants(None, native))
            assert variants, (name, variant_size)
            for options in variants:
                backend = (options or {}).get("backend", spec.supported_backends[0])
                assert backend in spec.supported_backends, (name, variant_size, options)
                expected_binding = (spec.backend_bindings or {}).get(
                    backend, BackendEnvBinding(spec.module, spec.class_name)
                )
                assert spec.binding_for(backend) == expected_binding


def test_documented_office_pair_from_cold_discovery_to_verification(tmp_path):
    guide = (
        Path(__file__).resolve().parents[3]
        / "docs/development/creating-benchmark-tasks.md"
    )
    section = (
        guide.read_text()
        .split("## Add a network scenario", 1)[1]
        .split("### Extend a scenario", 1)[0]
    )
    declaration, lab = re.findall(r"```python\n(.*?)```", section, re.DOTALL)
    package = tmp_path / "net_env" / "office_pair"
    package.mkdir(parents=True)
    (package / "scenario.py").write_text(declaration)
    (package / "lab.py").write_text(lab)

    check = """import sys
from unittest.mock import Mock
import nika
nika.__path__.append(sys.argv[1])
from nika.net_env import NetworkEnvBase
from nika.net_env.base import ProbePath
from nika.net_env.net_env_pool import (
    get_net_env_instance, get_probe_path, list_all_net_envs, load_net_env_class,
    resolve_scenario_topo_size, scenario_requires_topo_size,
)

name = "office_pair"
spec = list_all_net_envs()[name]
assert spec.supported_backends == ("kathara",) and spec.benchmark_excluded
assert spec.tags == ("link", "icmp", "pc")
assert spec.module not in sys.modules and "Kathara" not in sys.modules
assert not scenario_requires_topo_size(name)
assert resolve_scenario_topo_size(name, None) is None

cls = load_net_env_class(name)
assert issubclass(cls, NetworkEnvBase) and cls.LAB_NAME == name
env = get_net_env_instance(name)
assert type(env) is cls and env.hosts == ["pc1", "pc2"]
assert env.machine_inventory.names_for_capability("linux") == env.hosts
assert env.get_topology() == [("pc1:eth0", "pc2:eth0")]
path = get_probe_path(name)
assert path == ProbePath("pc1", "192.0.2.2", peer_host="pc2")
assert cls.host_probe_path("pc2", path, peer_host=None) == ProbePath(
    "pc2", "192.0.2.1", peer_host="pc1"
)

env.runtime = Mock()
for verify in (env.startup_verify_lab, env.verify_lab):
    for received in (1, 0):
        env.runtime.exec.reset_mock()
        env.runtime.exec.return_value = f"1 packets transmitted, {received} received"
        result = verify()
        assert result["verified"] is bool(received)
        assert result["checks"] == {"pc2_reachable": bool(received)}
        env.runtime.exec.assert_called_once()
        host, command = env.runtime.exec.call_args.args
        assert host == "pc1" and "192.0.2.2" in command and "-c 1 " in command
        assert 0 < env.runtime.exec.call_args.kwargs["timeout"] <= 15
"""
    subprocess.run([sys.executable, "-c", check, str(tmp_path)], check=True)
