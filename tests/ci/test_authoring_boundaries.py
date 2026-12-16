"""Repository-wide architecture, layering, import-hygiene, and public API gates."""

from __future__ import annotations

import ast
import importlib
import inspect
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import fields
from importlib.util import resolve_name
from pathlib import Path
from typing import NamedTuple

import pytest

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
ROOT = SRC_ROOT / "nika"
SDK_ROOT = REPO_ROOT / "sdk" / "python"

# Lowest layer first. A module may import its own layer and the ones below it.
LAYERS: tuple[tuple[str, ...], ...] = (
    ("agent", "config", "utils"),
    ("engine_protocol", "incident", "run_config"),
    (
        "evaluator",
        "failures",
        "net_env",
        "probes",
        "release",
        "runtime",
        "schedule",
        "service",
        "task",
        "task_identity",
        "telemetry",
        "topology",
        "traffic",
        "validation",
    ),
    ("benchmark_engine", "execution", "firecracker", "mcp", "remote"),
    ("agents", "metrics"),
    (
        "audit",
        "benchmark",
        "cli",
        "inspect",
        "rollout",
        "tui",
        "workflows",
    ),
)
LAYER_OF = {name: level for level, names in enumerate(LAYERS) for name in names}

# Existing imports that point up the layers. Remove an entry with its last
# import; do not add one.
KNOWN_UPWARD_IMPORTS = {
    ("evaluator", "agents"),
    ("evaluator", "mcp"),
    ("execution", "metrics"),
    ("firecracker", "agents"),
    ("release", "mcp"),
    ("release", "remote"),
    ("utils", "incident"),
}

# Rules the layer order does not express: within a layer, or downward.
PACKAGE_FORBIDDEN_IMPORTS: dict[str, set[str]] = {
    "agents": {"evaluator"},
    "benchmark_engine": {"firecracker"},
    "engine_protocol": {"agent"},
    "execution": {"benchmark_engine", "mcp"},
    "failures": {"agent"},
    "incident": {"agent"},
    "mcp": {"benchmark_engine"},
    "metrics": {"execution"},
    "net_env": {"agent"},
    "probes": {"failures", "net_env", "release", "validation"},
    "run_config": {"agent"},
    "runtime": {"telemetry"},
    "schedule": {"agent"},
    "service": {"traffic"},
    "task": {"agent"},
    "task_identity": {"agent"},
    "telemetry": {"service"},
    "workflows": {"cli", "tui"},
}

MAX_SOURCE_LINES = 1000

# Shared failure infrastructure modules that validation/symptom may import from.
FAILURE_SHARED_PACKAGES = {"rca", "support", "__pycache__"}

# Explicit reviewed allowlist of dynamic import sites in src/nika/:
# (relative_path, enclosing_scope, function_name) -> expected call count.
REVIEWED_DYNAMIC_IMPORTS: dict[tuple[str, str, str], int] = {
    ("__init__.py", "<module>.__getattr__", "import_module"): 1,
    ("agents/registry.py", "<module>.AgentSpec.load_class", "import_module"): 1,
    ("cli/commands/env.py", "<module>.env_render", "import_module"): 1,
    (
        "cli/lazy_group.py",
        "<module>.LazyTyperGroup._load_lazy_command",
        "import_module",
    ): 1,
    ("execution/__init__.py", "<module>.__getattr__", "import_module"): 1,
    ("failures/registry.py", "<module>._register_failures", "import_module"): 2,
    (
        "failures/support/router_ops.py",
        "<module>._fault_ops_factory",
        "import_module",
    ): 1,
    ("firecracker/image.py", "<module>._router_attr", "import_module"): 1,
    ("mcp/gateway/app.py", "<module>._load_mcp", "import_module"): 1,
    ("net_env/isp/capacity.py", "<module>._router_memory_mib", "import_module"): 1,
    ("net_env/native_routers.py", "<module>.native_platform", "import_module"): 1,
    ("net_env/net_env_pool.py", "<module>._discover_scenarios", "import_module"): 1,
    ("net_env/net_env_pool.py", "<module>.load_net_env_class", "import_module"): 1,
    (
        "net_env/net_env_pool.py",
        "<module>.scenario_path_rate_limit_kbps",
        "import_module",
    ): 1,
    (
        "net_env/net_env_pool.py",
        "<module>.scenario_baseline_traffic",
        "import_module",
    ): 1,
    (
        "net_env/net_env_pool.py",
        "<module>.scenario_device_profile_sizes",
        "import_module",
    ): 1,
    (
        "net_env/net_env_pool.py",
        "<module>.deployment_licensed_images",
        "import_module",
    ): 1,
    ("net_env/net_env_pool.py", "<module>.get_net_env_instance", "import_module"): 1,
    ("net_env/synthesis/rendered.py", "<module>.stores_configs", "import_module"): 1,
    (
        "workflows/benchmark/profile_validation.py",
        "<module>.profile_image",
        "import_module",
    ): 1,
    ("workflows/leaderboard/__init__.py", "<module>.__getattr__", "import_module"): 1,
}


class _Import(NamedTuple):
    line: int
    source: str
    symbol: str | None
    top_level: bool

    @property
    def target(self) -> str:
        return f"{self.source}.{self.symbol}" if self.symbol else self.source


def _imports(tree: ast.Module, package: str) -> Iterator[_Import]:
    top_level = set(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield _Import(node.lineno, alias.name, None, node in top_level)
        elif isinstance(node, ast.ImportFrom):
            source = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield _Import(node.lineno, source, alias.name, node in top_level)


class _Source(NamedTuple):
    lines: int
    imports: tuple[_Import, ...]
    dynamic: tuple[tuple[str, str, str, int], ...]


@pytest.fixture(scope="module")
def sources() -> dict[Path, _Source]:
    """Parse each source once. Keep the facts needed by the gates, not the ASTs."""
    result = {}
    for path in sorted(ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        visitor = _DynamicImportVisitor(path.relative_to(ROOT).as_posix())
        visitor.visit(tree)
        package = ".".join(path.parent.relative_to(SRC_ROOT).parts)
        result[path] = _Source(
            len(text.splitlines()), tuple(_imports(tree, package)), tuple(visitor.sites)
        )
    return result


def _cyclic_components(graph: dict[str, set[str]]) -> list[list[str]]:
    """Kosaraju's two passes, retaining self-loops and multi-module components."""
    reverse: dict[str, set[str]] = {name: set() for name in graph}
    for source, targets in graph.items():
        for target in targets:
            reverse[target].add(source)

    seen: set[str] = set()

    def visit(name: str, edges: dict[str, set[str]], order: list[str]) -> None:
        if name in seen:
            return
        seen.add(name)
        for target in edges[name]:
            visit(target, edges, order)
        order.append(name)

    finished: list[str] = []
    for name in graph:
        visit(name, graph, finished)
    seen.clear()
    cycles = []
    for name in reversed(finished):
        if name in seen:
            continue
        component: list[str] = []
        visit(name, reverse, component)
        if len(component) > 1 or name in graph[name]:
            cycles.append(sorted(component))
    return sorted(cycles)


def test_static_import_cycles(sources) -> None:
    modules = {
        ".".join(path.relative_to(SRC_ROOT).with_suffix("").parts).removesuffix(
            ".__init__"
        ): path
        for path in sources
    }
    direct: dict[str, set[str]] = {name: set() for name in modules}
    expanded: dict[str, set[str]] = {name: set() for name in modules}
    for name, path in modules.items():
        for entry in sources[path].imports:
            # A name imported from a package can itself be a submodule.
            target = entry.target if entry.target in modules else entry.source
            if target in modules:
                expanded[name].add(target)
                if entry.top_level:
                    direct[name].add(target)

    assert not (cycles := _cyclic_components(direct)), cycles
    cycles = _cyclic_components(expanded)
    assert len(cycles) <= 10, cycles
    assert all(len(group) <= 10 for group in cycles), cycles


def _private_runner_imports(imports) -> set[str]:
    return {
        entry.target
        for entry in imports
        if entry.target.startswith("nika.execution.schedule")
        and entry.target.rsplit(".", 1)[-1] in {"_RUNNERS", "_RUNNERS_LOCK"}
    }


def test_runner_gate_resolves_local_and_typing_imports() -> None:
    tree = ast.parse(
        "def local():\n    from ..execution.schedule import _RUNNERS as runners\n"
        "if TYPE_CHECKING:\n    from nika.execution.schedule_owner import _RUNNERS_LOCK\n"
    )
    assert _private_runner_imports(_imports(tree, "nika.remote")) == {
        "nika.execution.schedule._RUNNERS",
        "nika.execution.schedule_owner._RUNNERS_LOCK",
    }


def _component(target: str) -> str | None:
    """The top-level ``nika`` module or package of *target*, or ``agent``."""
    root, _, rest = target.partition(".")
    if root == "agent":
        return root
    return rest.partition(".")[0] if root == "nika" and rest else None


def test_every_component_has_one_layer() -> None:
    present = {
        path.stem
        for path in ROOT.iterdir()
        if (path.is_dir() and any(path.rglob("*.py"))) or path.suffix == ".py"
    } - {"__init__"}
    assert present | {"agent"} == LAYER_OF.keys()
    assert sum(map(len, LAYERS)) == len(LAYER_OF)


def test_one_way_package_layering(sources) -> None:
    protocol = ROOT / "benchmark_engine/protocol.py"
    assert protocol in sources
    violations = []
    upward = set()
    for path, source in sources.items():
        if path == ROOT / "__init__.py":
            continue  # Lazy public names; the cold-import test covers it.
        rel = path.relative_to(ROOT)
        own = path.stem if len(rel.parts) == 1 else rel.parts[0]
        forbidden = set(PACKAGE_FORBIDDEN_IMPORTS.get(own, ()))
        if path == protocol:
            forbidden |= {"agent", "evaluator"}
        for entry in source.imports:
            target = _component(entry.target)
            if target not in LAYER_OF:
                continue
            if target in forbidden:
                violations.append(f"{rel}:{entry.line} imports {entry.target}")
            elif LAYER_OF[target] > LAYER_OF[own]:
                upward.add((own, target))
                if (own, target) not in KNOWN_UPWARD_IMPORTS:
                    violations.append(
                        f"{rel}:{entry.line} imports {entry.target} from a higher layer"
                    )
        if own != "execution":
            for target in _private_runner_imports(source.imports):
                violations.append(f"{rel} imports {target}")
    assert not violations, "\n".join(sorted(violations))
    assert upward == KNOWN_UPWARD_IMPORTS, "Remove the entries no import needs"


# State paths follow NIKA_STATE_DIR, which the Python API loads after import.
STATE_PATH_FUNCTIONS = {
    "benchmark_runs_dir",
    "cache_dir",
    "runtime_dir",
    "sessions_db",
    "sessions_dir",
    "state_dir",
}


def _import_time_calls(node: ast.AST) -> Iterator[ast.Call]:
    """Calls that run while a module is imported, including defaults and decorators."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        now = [*node.args.defaults, *filter(None, node.args.kw_defaults)]
        if not isinstance(node, ast.Lambda):
            now += node.decorator_list
        for child in now:
            yield from _import_time_calls(child)
        return
    if isinstance(node, ast.Call):
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _import_time_calls(child)


def test_state_paths_are_never_resolved_at_import(sources) -> None:
    frozen = []
    for path in sources:
        for call in _import_time_calls(ast.parse(path.read_text(encoding="utf-8"))):
            func = call.func
            name = func.attr if isinstance(func, ast.Attribute) else ""
            name = func.id if isinstance(func, ast.Name) else name
            if name in STATE_PATH_FUNCTIONS:
                frozen.append(f"{path.relative_to(ROOT)}:{call.lineno} calls {name}()")
    assert not frozen, "\n".join(frozen)


def test_import_time_calls_include_defaults_and_class_bodies() -> None:
    tree = ast.parse(
        "A = f1()\nclass C:\n    x = f2()\n    def m(self, a=f3()):\n        f4()\n"
        "y = lambda: f5()\n"
    )
    assert [c.func.id for c in _import_time_calls(tree)] == ["f1", "f2", "f3"]


def test_source_files_stay_modular(sources) -> None:
    oversized = {
        str(path.relative_to(ROOT)): source.lines
        for path, source in sources.items()
        if source.lines >= MAX_SOURCE_LINES
    }
    assert not oversized, f"Expected fewer than {MAX_SOURCE_LINES} lines: {oversized}"


def test_private_names_stay_inside_their_package(sources) -> None:
    violations = [
        f"{path.relative_to(SRC_ROOT)}:{line} imports {module}.{symbol}"
        for path, parsed in sorted(sources.items())
        for line, module, symbol, _ in parsed.imports
        if symbol is not None
        and symbol.startswith("_")
        and not symbol.startswith("__")
        and module.partition(".")[0] in {"agent", "nika"}
        and not _same_package(path, module)
    ]
    assert not violations, "\n".join(violations)


def _same_package(path: Path, module: str) -> bool:
    package = ".".join(path.relative_to(SRC_ROOT).parent.parts)
    return module == package or module.rpartition(".")[0] == package


def test_symptom_probes_do_not_depend_on_concrete_failures(sources) -> None:
    concrete_failure_domains = {
        entry.name
        for entry in (ROOT / "failures").iterdir()
        if entry.is_dir() and entry.name not in FAILURE_SHARED_PACKAGES
    }
    assert concrete_failure_domains, "Expected concrete failure domain packages"

    violations = []
    for path in sorted((ROOT / "validation" / "symptom").rglob("*.py")):
        for line, module, symbol, _ in sources[path].imports:
            target = f"{module}.{symbol}" if symbol else module
            parts = target.split(".")
            if (
                parts[:2] == ["nika", "failures"]
                and len(parts) > 2
                and parts[2] in concrete_failure_domains
            ):
                violations.append(f"{path.relative_to(ROOT)}:{line} imports {target}")
    assert not violations, "\n".join(violations)


class _DynamicImportVisitor(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.scope: list[str] = ["<module>"]
        self.sites: list[tuple[str, str, str, int]] = []
        self._aliases: dict[str, str] = {}

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module in {"importlib", "builtins"}:
            for alias in node.names:
                if alias.name in {"import_module", "__import__"}:
                    self._aliases[alias.asname or alias.name] = alias.name
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        called: str | None = None
        if isinstance(fn, ast.Name):
            if fn.id in {"import_module", "__import__"}:
                called = fn.id
            elif fn.id in self._aliases:
                called = self._aliases[fn.id]
        elif isinstance(fn, ast.Attribute) and fn.attr in {
            "import_module",
            "__import__",
        }:
            called = fn.attr
        if called is not None:
            self.sites.append((self.rel, ".".join(self.scope), called, node.lineno))
        self.generic_visit(node)


def test_dynamic_import_visitor_detects_aliases() -> None:
    source = (
        "from importlib import import_module as load_mod\n"
        "from builtins import __import__ as raw_imp\n"
        "def f():\n"
        "    load_mod('x')\n"
        "    raw_imp('y')\n"
    )
    visitor = _DynamicImportVisitor("fixture.py")
    visitor.visit(ast.parse(source))
    assert visitor.sites == [
        ("fixture.py", "<module>.f", "import_module", 4),
        ("fixture.py", "<module>.f", "__import__", 5),
    ]


def test_dynamic_imports_are_reviewed(sources) -> None:
    counts: dict[tuple[str, str, str], int] = {}
    lines_by_site: dict[tuple[str, str, str], list[int]] = {}
    for source in sources.values():
        for rel, scope, called, lineno in source.dynamic:
            key = (rel, scope, called)
            counts[key] = counts.get(key, 0) + 1
            lines_by_site.setdefault(key, []).append(lineno)

    unreviewed = [
        f"{rel}:{lines_by_site[(rel, scope, called)]} {scope} calls {called} "
        f"(found {count}, expected {REVIEWED_DYNAMIC_IMPORTS.get((rel, scope, called), 0)})"
        for (rel, scope, called), count in sorted(counts.items())
        if count > REVIEWED_DYNAMIC_IMPORTS.get((rel, scope, called), 0)
    ]
    stale = [
        f"{rel} {scope} {called} (expected {expected}, found {counts.get((rel, scope, called), 0)})"
        for (rel, scope, called), expected in sorted(REVIEWED_DYNAMIC_IMPORTS.items())
        if counts.get((rel, scope, called), 0) < expected
    ]
    assert not unreviewed, "Unreviewed dynamic import(s):\n" + "\n".join(unreviewed)
    assert not stale, "Stale dynamic import allowlist entries:\n" + "\n".join(stale)


@pytest.mark.parametrize("module", ["nika.probes", "nika.service.lab"])
def test_package_imports_first_without_a_cycle(module) -> None:
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True)


def test_cold_imports_stay_lightweight_and_pure() -> None:
    probe = r"""
import os
import subprocess
import sys

orig_path = os.environ.get("PATH")
real_popen = subprocess.Popen
spawned = []


def _tracking_popen(*args, **kwargs):
    spawned.append((args, kwargs))
    return real_popen(*args, **kwargs)


subprocess.Popen = _tracking_popen
try:
    import nika

    eager_nika = sorted(
        m for m in sys.modules if m.startswith("nika.")
    )
    assert eager_nika == [], f"import nika eagerly imported: {eager_nika}"

    import nika.config

    assert spawned == [], f"import nika.config spawned subprocesses: {spawned}"
    assert os.environ.get("PATH") == orig_path, "import nika.config mutated PATH"
finally:
    subprocess.Popen = real_popen

import nika.benchmark
import nika.benchmark_engine.protocol
import nika.failures
import nika.net_env
import nika.probes
import nika.run_config.schema
import nika.task

forbidden_prefixes = (
    "nika.workflows",
    "nika.agents",
    "nika.remote",
    "nika.cli",
    "nika.tui",
    "agent",
    "docker",
    "kathara",
    "Kathara",
    "kubernetes",
    "httpx",
    "langchain",
    "openai",
    "typer",
    "rich",
)
loaded = sorted(
    m
    for m in sys.modules
    if any(m == prefix or m.startswith(prefix + ".") for prefix in forbidden_prefixes)
)
assert loaded == [], f"Cold imports pulled forbidden modules: {loaded}"
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Cold-import subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def _sdk_bundled_packages() -> list[str]:
    hatch_path = SDK_ROOT / "hatch_build.py"
    tree = ast.parse(hatch_path.read_text(encoding="utf-8"))
    packages: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
            values = [
                elt.value
                for elt in node.iter.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            if values and all(v == "agent" or v.startswith("agent/") for v in values):
                packages.extend(values)
    return packages


def test_sdk_python_isolation_has_zero_nika_imports() -> None:
    bundled_packages = _sdk_bundled_packages()
    assert bundled_packages, (
        "Failed to extract bundled packages from sdk/python/hatch_build.py"
    )

    files_to_check: list[tuple[Path, Path]] = [
        (path, SDK_ROOT) for path in sorted(SDK_ROOT.rglob("*.py"))
    ]
    for pkg in bundled_packages:
        pkg_dir = SRC_ROOT / pkg
        assert pkg_dir.is_dir(), f"Missing SDK bundled package {pkg_dir}"
        for path in sorted(pkg_dir.iterdir()):
            if path.is_file() and path.suffix == ".py":
                files_to_check.append((path, SRC_ROOT))

    violations = []
    for path, base in files_to_check:
        package = ".".join(path.parent.relative_to(base).parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for entry in _imports(tree, package):
            if entry.target.partition(".")[0] == "nika":
                violations.append(
                    f"{path.relative_to(REPO_ROOT)}:{entry.line} imports {entry.target}"
                )
    assert not violations, "\n".join(sorted(violations))


PUBLIC_API_EXPECTATIONS: dict[str, set[str]] = {
    "nika": {"RunConfig", "Task", "__version__", "run"},
    "nika.rollout": {"RolloutRequest", "RolloutResult", "run_rollout"},
    "nika.benchmark": {"RunConfig", "Task", "run"},
    "nika.task": {
        "Task",
        "resolve_incident",
        "task_definition",
        "validate_inject_params",
        "validate_inject_values",
    },
    "nika.incident": {
        "HEALTHY_FAILURE",
        "diagnosis_prompt",
        "is_healthy_case",
        "join_failure_label",
        "nested_inject_map",
        "row_failures",
    },
    "nika.task_identity": {
        "benchmark_option_id",
        "benchmark_row_fingerprint",
        "describe_task_payload",
        "index_rows_by_task_id",
        "parse_task_selector",
        "sanitize_token",
        "task_catalog_entry",
        "task_grid_sha256",
        "task_id_for_row",
        "task_id_matches_pair",
        "task_label",
    },
    "nika.schedule": {
        "Burst",
        "Repeat",
        "Schedule",
        "ScheduledAction",
        "ScheduledEvent",
        "Seconds",
        "normalize_schedule",
        "schedule_for_task",
        "seconds",
    },
    "nika.net_env": {
        "BackendEnvBinding",
        "NetEnvSpec",
        "NetworkEnvBase",
        "NodeRole",
        "ProbePath",
        "build_lab_verify_result",
        "nika_image",
    },
    "nika.failures": {
        "CustomProbes",
        "Failure",
        "FailureDomain",
        "HostFailure",
        "build_verify_result",
        "interface_on",
    },
    "nika.probes": {
        "BGP_SLACK_SEC",
        "CommandResult",
        "HttpDownloadStats",
        "IGP_WAIT_SEC",
        "POLL_SEC",
        "PingStats",
        "TcpSocketStats",
        "VerifyCollection",
        "VerifyCommand",
        "bgp_neighbors",
        "build_lab_verify_result",
        "build_verify_result",
        "collect_verify_commands",
        "default_route_via",
        "exec_for_discovery",
        "exec_or_empty",
        "frr_bgp_established_peers",
        "frr_isis_neighbors",
        "frr_ospf_full_router_ids",
        "host_addresses",
        "host_has_ipv4",
        "http_body_time_ms",
        "http_command",
        "http_download_stats",
        "http_ok",
        "http_time_ms",
        "iperf_tcp_metrics",
        "iperf_throughput_bps",
        "link_up",
        "load_json",
        "median_float",
        "median_throughput_bps",
        "mesh_ping_command",
        "nodes_deployed",
        "normalize_prefix",
        "ospf_neighbors",
        "parse_ping_stats",
        "parse_tcp_socket_stats",
        "ping_command",
        "ping_df_probe",
        "ping_mtu_blackhole",
        "ping_ok",
        "ping_stats",
        "ping_unreachable",
        "primary_ipv4",
        "process_running",
        "route_query",
        "service_active",
        "srl_bgp_established_peers",
        "start_iperf3_server",
        "stop_iperf3_server",
        "tcp_socket_stats",
        "vtysh_exec",
    },
    "nika.release": {
        "BENCHMARK_ID",
        "BENCHMARK_ID_ALIASES",
        "BenchmarkRelease",
        "CLASS_CLAB",
        "CLASS_K8S",
        "CLASS_LARGE",
        "CLASS_LIGHT",
        "DEFAULTS_V1",
        "DEFAULT_RELEASE_VERSION",
        "EngineProvenance",
        "FrontendProvenance",
        "HEAVY_CLASSES",
        "HostProvenance",
        "OFFICIAL_REPO",
        "OfficialReleaseUnavailable",
        "Provenance",
        "RELEASES_DIR",
        "RELEASE_ACCESS_ROLE",
        "RELEASE_MANIFEST_FILE",
        "REQUIRED_SPLIT_BACKENDS",
        "REQUIRED_SPLIT_FAMILIES",
        "REQUIRED_SPLIT_SCALES",
        "RESOURCES_V1",
        "RUN_CONFIG_FILENAME",
        "ReleaseDrift",
        "ReleaseError",
        "ReleaseReference",
        "ReleaseSource",
        "ResourceClass",
        "SCHEMA_VERSION",
        "SCHEMA_VERSIONS",
        "SCORING",
        "SUBMISSION_MODES",
        "SplitName",
        "TOOLS_V1",
        "VALID_SPLITS",
        "build_provenance",
        "check_schema_version",
        "collect_images_for_cases",
        "collect_images_for_scenarios",
        "describe_drift",
        "ensure_release_images",
        "freeze_release",
        "freeze_split_release",
        "list_releases",
        "load_reference_release",
        "load_release",
        "load_release_at",
        "load_release_from_dir",
        "load_run_record",
        "merge_run_config",
        "normalize_split",
        "normalize_version_selector",
        "official_release_drift",
        "parse_release_ref",
        "pinned_run_engine",
        "read_git_commit",
        "release_drift",
        "release_tag",
        "releases_dir",
        "resolve_release_commit",
        "resolve_release_dir",
        "resource_class_for_row",
        "run_results_fields",
        "verify_dev_test_isolation",
        "verify_engine",
        "verify_local_release_tasks",
        "verify_task_list",
        "write_release_manifest",
    },
    "nika.execution": {
        "PreparedFailure",
        "PresenceWatch",
        "ScheduleError",
        "SessionScheduler",
        "cancel_session_schedule",
        "cleanup_session_sandbox",
        "close_session",
        "generic_eval",
        "grade_trial",
        "inject_failure",
        "inject_prepared_failure",
        "list_session_containers",
        "list_sessions",
        "prepare_failure",
        "scheduler_for",
        "session_net_env",
        "start_net_env",
        "wipe_all_containerlab_labs",
        "wipe_kathara_labs",
    },
    "nika.benchmark_engine.protocol": {
        "API_VERSION",
        "API_VERSIONS",
        "AccessPolicy",
        "AgentAccess",
        "AgentEndpoints",
        "AgentTask",
        "ENGINE_TOKEN_HEADER",
        "EngineDescription",
        "EngineError",
        "FailureOutcome",
        "FaultCheck",
        "GatewayRequest",
        "HostInfo",
        "LifecycleProtocol",
        "RESERVED_METRIC_KEYS",
        "Resource",
        "SCORE_STATUSES",
        "SUMMARY_METADATA_COLUMNS",
        "ScoreStatus",
        "ScoreValue",
        "Scores",
        "TRACE_KEYS",
        "TaskInfo",
        "TaskList",
        "TrialHandle",
        "TrialRequest",
        "TrialState",
        "TrialStatus",
        "UnsupportedContractVersion",
        "extract_trial_metrics",
        "require_supported",
    },
    "agent": {"CONTRACT_VERSION", "DiagnosisAgent", "__version__"},
    "agent.base": {
        "DiagnosisAgent",
        "max_steps_report",
        "print_phase",
        "run_submission_phase",
    },
    "agent.protocols": {"DIAGNOSIS", "PHASES", "SUBMISSION"},
    "agent.runtime.contract": {
        "CONTRACT_VERSION",
        "DEEPSEEK_ANTHROPIC_BASE_URL",
        "DEEPSEEK_OPENAI_BASE_URL",
        "DiagnosisReport",
        "ENV_ANTHROPIC_API_KEY",
        "ENV_ANTHROPIC_AUTH_TOKEN",
        "ENV_ANTHROPIC_BASE_URL",
        "ENV_CLAUDE_CODE_OAUTH_TOKEN",
        "ENV_DEEPSEEK_API_KEY",
        "ENV_DEEPSEEK_BASE_URL",
        "ENV_HOST_MODEL_BUDGET",
        "ENV_OPENAI_API_KEY",
        "ENV_OPENAI_BASE_URL",
        "ENV_WORKSPACE",
        "ERROR_PREFIX",
        "MESSAGES_FILENAME",
        "REASONING_EFFORT_LEVELS",
        "REPORT_FILENAME",
        "RUNTIME_ENV_FILENAME",
        "SESSION_HEADER",
        "SESSION_TOKEN_HEADER",
        "SKILLS_DIRNAME",
        "SUBMISSION_CONTEXT_FILENAME",
        "SUBMISSION_SERVER",
        "SUPPORTED_PROVIDERS",
        "SubmissionContext",
        "TASK_FILENAME",
        "TEST_SKILL_NAME",
        "UNAUTHENTICATED_API_KEY",
        "filter_phase_servers",
        "is_report_text",
        "is_text_map",
        "normalize_usage",
    },
    "agent.submission": {"submit_with_agent_model"},
}


def test_public_api_surface_contract() -> None:
    import agent
    import agent.runtime.contract as agent_contract
    import nika
    import nika.benchmark_engine.protocol as engine_protocol

    assert isinstance(nika.__version__, str) and nika.__version__
    assert isinstance(agent.__version__, str) and agent.__version__
    assert isinstance(agent.CONTRACT_VERSION, int) and agent.CONTRACT_VERSION >= 1
    assert agent.CONTRACT_VERSION == agent_contract.CONTRACT_VERSION
    assert (
        isinstance(engine_protocol.API_VERSION, int)
        and engine_protocol.API_VERSION >= 1
    )

    from nika import engine_protocol as canonical

    for symbol in engine_protocol.__all__:
        assert getattr(engine_protocol, symbol) is getattr(canonical, symbol), symbol

    for module_name, expected in PUBLIC_API_EXPECTATIONS.items():
        mod = importlib.import_module(module_name)
        exported = getattr(mod, "__all__", None)
        assert isinstance(exported, list), (
            f"{module_name} must define __all__ as a list"
        )
        assert len(exported) == len(set(exported)), (
            f"{module_name}.__all__ contains duplicate names"
        )
        assert set(exported) == expected, module_name
        for symbol in exported:
            assert hasattr(mod, symbol), (
                f"{module_name}.__all__ lists {symbol!r}, which cannot be resolved"
            )


def test_lazy_package_dir_lists_public_exports_without_importing() -> None:
    probe = r"""
import sys
import nika
import agent

nika_names = dir(nika)
for expected in ("RunConfig", "Task", "__version__", "run"):
    assert expected in nika_names, f"dir(nika) missing {expected}"
eager_nika = sorted(m for m in sys.modules if m.startswith("nika."))
assert eager_nika == [], f"dir(nika) triggered lazy imports: {eager_nika}"

agent_names = dir(agent)
for expected in ("CONTRACT_VERSION", "DiagnosisAgent", "__version__"):
    assert expected in agent_names, f"dir(agent) missing {expected}"
eager_agent = sorted(m for m in sys.modules if m.startswith("agent."))
assert eager_agent == [], f"dir(agent) triggered lazy imports: {eager_agent}"
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Lazy __dir__ probe failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def _call_shape(function) -> str:
    """Keep Python's /, *, *args and **kwargs markers and elide default values."""
    signature = inspect.signature(function)
    empty = inspect.Parameter.empty
    parameters = [
        param.replace(
            annotation=empty, default=empty if param.default is empty else ...
        )
        for param in signature.parameters.values()
    ]
    prefix = "async " if inspect.iscoroutinefunction(function) else ""
    return prefix + str(
        signature.replace(parameters=parameters, return_annotation=empty)
    ).replace("=Ellipsis", "=...")


def test_public_api_signature_contract() -> None:
    import nika
    import nika.execution
    import nika.release
    import nika.rollout
    from agent import DiagnosisAgent
    from nika.engine_protocol import LifecycleProtocol
    from nika.failures import Failure
    from nika.net_env import NetEnvSpec

    lifecycle = {
        "describe": "(self, release=...)",
        "list_tasks": "(self, release, split)",
        "start_trial": "(self, request)",
        "begin": "(self, handle)",
        "schedule_operation": "(self, handle, operation)",
        "agent_endpoints": "(self, handle, request)",
        "close_agent_endpoints": "(self, handle)",
        "score": "(self, handle, *, infra_evidence=..., release=...)",
        "stop_trial": "(self, handle, *, status=...)",
    }
    assert {
        name: _call_shape(method)
        for name, method in vars(LifecycleProtocol).items()
        if not name.startswith("_") and callable(method)
    } == lifecycle

    required = "lab_name module class_name tags supported_backends".split()
    optional = (
        "topo_size backend_bindings deploy_defaults family heavy_lab benchmark_excluded "
        "coverage_major licensed_images k8s_image_cache fixed_cluster linux_pmtu vm_memory "
        "vm_cpus session_metadata_params device_profiles containerlab_device_profiles "
        "nominal_path_rtt_ms catalog_order coverage_variants"
    ).split()
    assert [field.name for field in fields(NetEnvSpec)] == required + optional
    signatures = {
        NetEnvSpec: "("
        + ", ".join(required + [f"{name}=..." for name in optional])
        + ")",
        nika.rollout.run_rollout: "(request, output_dir)",
        nika.run: "(tasks, *, config=..., n_trials=..., task_ids=...)",
        nika.release.load_release: "(ref=..., *, split=..., read_tasks=...)",
        nika.execution.start_net_env: (
            "(scenario, topo_size, *, redeploy=..., instance_tag=..., session_tag=..., "
            "result_dir=..., session_id=..., session_dir=..., topo=..., igp=..., "
            "metric_strategy=..., constant_metric=..., bgp_mode=..., rpki=..., backend=..., "
            "device_profile=..., static_validation=..., routing_parameters=..., "
            "routing_model=..., routing_configs=..., telemetry=..., traffic=..., "
            "defer_background_traffic=..., defer_business_traffic=..., "
            "agent_session_id=...)"
        ),
        nika.execution.close_session: (
            "(session_id=..., *, undeploy=..., stop_all=..., session_dir=..., status=..., "
            "expected_agent_session_id=..., expected_session_dir=...)"
        ),
        DiagnosisAgent.__init__: (
            "(self, session_id, model=..., llm_provider=..., max_steps=..., "
            "reasoning_effort=..., max_tokens=..., stream_output=...)"
        ),
        DiagnosisAgent.message_logger: "(self, phase=...)",
        DiagnosisAgent.diagnose: "async (self, task_description)",
        DiagnosisAgent.submit: "async (self, diagnosis_report, context)",
        DiagnosisAgent.diagnosis_mcp_config: "(self)",
        DiagnosisAgent.run_diagnosis: "async (self, task_description)",
        DiagnosisAgent.run_submission: "async (self, diagnosis_report, context)",
        DiagnosisAgent.print_phase: "(self, phase, message)",
        Failure.__init__: "(self, scenario_name=..., **kwargs)",
        Failure.is_compatible: "(target, device_profile=..., *, backend=...)",
        Failure.init_runtime: "(self, scenario_name, **kwargs)",
        Failure.parse_params: "(self, params=..., **overrides)",
        Failure.resolve_params: "(self, params=..., **overrides)",
        Failure.check_runtime_compatible: "(self, *, operation)",
        Failure.check_native_targets: "(self, params, *, operation)",
        Failure.recheck_artifact: "(self, params)",
        Failure.root_cause_resources: "(self, params)",
        Failure.oracle_playbook: "(self, params)",
        Failure.get_ground_truth: "(self)",
        Failure.get_task_description: "(self)",
    }
    for function, expected in signatures.items():
        assert _call_shape(function) == expected, function.__qualname__


def test_registered_failure_lifecycle_signatures() -> None:
    # Failure declares the hooks, but their implementations live on subclasses.
    from nika.failures.registry import failure_classes

    failures = failure_classes()
    assert failures
    for name, failure in failures.items():
        for hook in ("inject_fault", "verify_fault", "recover_fault"):
            assert _call_shape(getattr(failure, hook)) == "(self, params)", (name, hook)


def test_provider_sets_stay_consistent_across_host_registry_and_sdk() -> None:
    import agent.runtime.contract as sdk_contract
    from nika.agents.registry import ALL_PROVIDERS as REGISTRY_ALL_PROVIDERS
    from nika.agents.registry import BUILTIN_AGENTS
    from nika.run_config.providers import (
        ALL_PROVIDERS as HOST_ALL_PROVIDERS,
    )
    from nika.run_config.providers import (
        BUILTIN_AGENT_PROVIDERS,
        SUPPORTED_PROVIDERS,
    )

    assert SUPPORTED_PROVIDERS == sdk_contract.SUPPORTED_PROVIDERS
    assert HOST_ALL_PROVIDERS == REGISTRY_ALL_PROVIDERS
    assert HOST_ALL_PROVIDERS == frozenset(sdk_contract.SUPPORTED_PROVIDERS)

    registry_by_id = {spec.id: spec for spec in BUILTIN_AGENTS}
    assert set(BUILTIN_AGENT_PROVIDERS) == set(registry_by_id)
    for agent_id, spec in registry_by_id.items():
        if spec.requires_provider:
            assert BUILTIN_AGENT_PROVIDERS[agent_id] == spec.providers, agent_id
        else:
            assert BUILTIN_AGENT_PROVIDERS[agent_id] is None, agent_id


def _pinned_module_exists(commit: str, module: str) -> bool:
    rel = "src/" + module.replace(".", "/")
    for candidate in (f"{rel}.py", f"{rel}/__init__.py"):
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}:{candidate}"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            return True
    return False


def _published_020_pins() -> list[str]:
    from nika.release.official import PUBLISHED_COMMITS

    return [commit[:12] for commit in PUBLISHED_COMMITS["0.2.0"]]


@pytest.mark.parametrize("pin", _published_020_pins())
def test_oracle_worker_uses_pinned_engine_compatible_imports(pin: str, sources) -> None:
    """_oracle_worker.py is sent as source into pinned 0.2.0+ engine containers."""
    from nika.workflows.benchmark.run_settings import PINNED_ENGINE_CAPABILITIES

    path = SRC_ROOT / "nika" / "workflows" / "benchmark" / "_oracle_worker.py"
    post_020_modules = (
        "nika.engine_protocol",
        "nika.execution",
        "nika.probes",
        "nika.release",
    )
    entries = sources[path].imports
    bad = [
        (lineno, target)
        for lineno, target, _symbol, _ in entries
        if any(
            target == prefix or target.startswith(f"{prefix}.")
            for prefix in post_020_modules
        )
    ]
    assert not bad, (
        "_oracle_worker.py runs inside pinned release engine containers and must "
        "not import post-0.2.0 module paths:\n"
        + "\n".join(f"  _oracle_worker.py:{ln} imports {t}" for ln, t in bad)
    )

    expected_020_unconditional = {
        ("nika.benchmark_engine", "use_engine"),
        ("nika.benchmark_engine.client", "EngineClient"),
        ("nika.benchmark_engine.protocol", "AgentAccess"),
        ("nika.benchmark_engine.protocol", "EngineError"),
        ("nika.run_config.loader", "set_run_config"),
        ("nika.run_config.schema", "RunConfig"),
        ("nika.workflows.agent.run", "start_agent"),
        ("nika.workflows.benchmark.outcomes", "is_endpoint_exception"),
    }
    expected_scheduled_only = {
        ("nika.benchmark_engine.protocol", "TrialHandle"),
        ("nika.benchmark_engine.schedule", "EngineSessionScheduler"),
    }
    nika_imports = {
        (target, symbol)
        for _ln, target, symbol, _ in entries
        if target == "nika" or target.startswith("nika.")
    }
    unexpected = nika_imports - (expected_020_unconditional | expected_scheduled_only)
    assert not unexpected, (
        "_oracle_worker.py added nika imports outside the pinned 0.2.0 allowlist: "
        f"{sorted(unexpected)}"
    )
    assert expected_020_unconditional <= nika_imports

    # Capability table must reflect that 0.1.0 lacks native Oracle while 0.2.0 ships it.
    assert PINNED_ENGINE_CAPABILITIES["489acb5e74e4"].native_oracle is False
    assert PINNED_ENGINE_CAPABILITIES["489acb5e74e4"].phase_tool_limits is False
    assert PINNED_ENGINE_CAPABILITIES[pin].native_oracle is True
    assert PINNED_ENGINE_CAPABILITIES[pin].phase_tool_limits is False

    # When the 0.2.0 commit is present in local Git, verify every unconditional module exists there.
    has_020 = (
        subprocess.run(
            ["git", "cat-file", "-e", f"{pin}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if has_020:
        missing_in_020 = sorted(
            {
                mod
                for mod, _sym in expected_020_unconditional
                if not _pinned_module_exists(pin, mod)
            }
        )
        assert not missing_in_020, (
            f"0.2.0 ({pin}) is missing _oracle_worker modules: {missing_in_020}"
        )
