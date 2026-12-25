"""Repository-wide architecture, layering, import-hygiene, and public API gates."""

from __future__ import annotations

import ast
import importlib
import inspect
import subprocess
import sys
import warnings
from collections.abc import Iterable, Iterator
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
    # Layer 0: Leaf utilities and standalone agent SDK
    ("agent", "config", "utils"),
    # Layer 1: Config and wire contracts
    ("engine_protocol", "incident", "run_config"),
    # Layer 2a: Core topology models and termination-point inventory
    ("topology",),
    # Layer 2b: Router-platform registry and fault-operations providers
    ("platforms",),
    # Layer 2c: Runtime, services, probes, telemetry, traffic, authoring, validation
    (
        "failures",
        "net_env",
        "probes",
        "runtime",
        "service",
        "telemetry",
        "traffic",
        "validation",
    ),
    # Layer 2d: Task contracts, schedules, identity, and pure engine-side scoring
    ("evaluator", "schedule", "task", "task_identity"),
    # Layer 3: Execution, MCP, release catalog/provenance, and Contract B engines
    ("benchmark_engine", "execution", "firecracker", "mcp", "release", "remote"),
    # Layer 4: Harness and metrics runtime (below frontend)
    ("agents", "metrics"),
    # Layer 5: Frontend evaluation, orchestration, and user tools
    (
        "audit",
        "benchmark",
        "cli",
        "evaluation",
        "inspect",
        "rollout",
        "tui",
        "workflows",
    ),
)
LAYER_OF = {name: level for level, names in enumerate(LAYERS) for name in names}

# Existing imports that point up the layers. Keep this empty; do not add entries.
KNOWN_UPWARD_IMPORTS: set[tuple[str, str]] = set()

# Rules the layer order does not express: within a layer, or downward.
PACKAGE_FORBIDDEN_IMPORTS: dict[str, set[str]] = {
    "agents": {"evaluator"},
    "benchmark_engine": {"firecracker"},
    "engine_protocol": {"agent"},
    "evaluator": {"agent"},
    "execution": {"benchmark_engine", "mcp"},
    "failures": {"agent"},
    "incident": {"agent"},
    "mcp": {"benchmark_engine"},
    "net_env": {"agent", "failures"},
    "platforms": {"agent"},
    "probes": {"failures", "net_env", "release", "validation"},
    "release": {"benchmark_engine", "execution", "firecracker", "remote"},
    "run_config": {"agent"},
    "runtime": {"failures", "service", "telemetry", "validation"},
    "schedule": {"agent"},
    "service": {"failures", "traffic", "validation"},
    "task": {"agent"},
    "task_identity": {"agent"},
    "telemetry": {"failures", "service", "validation"},
    "traffic": {"failures", "validation"},
    "workflows": {"cli", "tui"},
}

MAX_SOURCE_LINES = 1000

# Shared failure infrastructure modules that validation/symptom may import from.
FAILURE_SHARED_PACKAGES = {"rca", "support", "__pycache__"}

# Each gate failure names one fix and the rule it enforces.
LAYER_RULE = "specs/architecture.md#package-layering-and-ownership"
GATE_RULE = "specs/architecture.md#enforced-boundaries-and-gates"
BOUNDARY_RULE = "specs/architecture.md#boundaries"
API_RULE = "specs/architecture.md#public-python-api-stability-versioning-and-deprecation-policy"
NAME_FIX = (
    "declare capability on NetEnvSpec or Failure metadata instead of branching on "
    "scenario/failure names. Reach scenarios and failures through their registries"
)
SHRINK_ONLY = "Allowlists only shrink. Do not add entries"
SCAN_SCOPE = (
    "The name gate skipped a shared package. Fix: scan every package outside the "
    "owning scenario or failure domain. Rule: specs/architecture.md#boundaries."
)


def _gate(violations: Iterable[str], fix: str, rule: str) -> str:
    """Format violations with the fix to apply and the rule that requires it."""
    return "\n".join([*sorted(violations), f"Fix: {fix}.", f"Rule: {rule}."])


def _warn_stale(name: str, stale: Iterable[str]) -> None:
    """Report allowlist entries that no file needs, without failing the gate."""
    if stale := sorted(stale):
        warnings.warn(
            f"{name} lists entries that no file needs: {stale}. "
            f"Fix: remove these entries from {name} in {Path(__file__).name}.",
            stacklevel=2,
        )


# Explicit reviewed allowlist of dynamic import sites in src/nika/:
# relative_path -> expected call count.
REVIEWED_DYNAMIC_IMPORTS: dict[str, int] = {
    "__init__.py": 1,
    "agents/registry.py": 1,
    "cli/commands/env.py": 1,
    "cli/lazy_group.py": 1,
    "execution/__init__.py": 1,
    "failures/registry.py": 2,
    "mcp/gateway/app.py": 1,
    "net_env/net_env_pool.py": 2,
    "net_env/synthesis/rendered.py": 1,
    "workflows/leaderboard/__init__.py": 1,
}


class _Import(NamedTuple):
    line: int
    source: str
    symbol: str | None
    top_level: bool

    @property
    def target(self) -> str:
        return f"{self.source}.{self.symbol}" if self.symbol else self.source


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _top_level_import_nodes(stmts: list[ast.stmt]) -> set[ast.AST]:
    """Collect import statements executed at module import time.

    Includes imports inside top-level ``try``/``except``/``else``/``finally``
    and top-level ``if`` branches, excluding ``if TYPE_CHECKING:`` blocks.
    """
    nodes: set[ast.AST] = set()
    for stmt in stmts:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            nodes.add(stmt)
        elif isinstance(stmt, ast.Try):
            nodes |= _top_level_import_nodes(stmt.body)
            for handler in stmt.handlers:
                nodes |= _top_level_import_nodes(handler.body)
            nodes |= _top_level_import_nodes(stmt.orelse)
            nodes |= _top_level_import_nodes(stmt.finalbody)
        elif isinstance(stmt, ast.If):
            if not _is_type_checking_guard(stmt.test):
                nodes |= _top_level_import_nodes(stmt.body)
            nodes |= _top_level_import_nodes(stmt.orelse)
    return nodes


def _imports(tree: ast.Module, package: str) -> Iterator[_Import]:
    top_level = _top_level_import_nodes(tree.body)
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

    cycle_fix = (
        "move the shared names into a lower module, or import inside the function "
        "that needs them. Do not raise the cycle caps"
    )
    cycles = _cyclic_components(direct)
    assert not cycles, _gate(map(str, cycles), cycle_fix, GATE_RULE)
    cycles = _cyclic_components(expanded)
    assert len(cycles) <= 8, _gate(map(str, cycles), cycle_fix, GATE_RULE)
    too_large = [str(group) for group in cycles if len(group) > 9]
    assert not too_large, _gate(too_large, cycle_fix, GATE_RULE)

    agent_root = SRC_ROOT / "agent"
    agent_modules: dict[str, Path] = {}
    agent_imports: dict[str, tuple[_Import, ...]] = {}
    for path in sorted(agent_root.rglob("*.py")):
        name = ".".join(path.relative_to(SRC_ROOT).with_suffix("").parts).removesuffix(
            ".__init__"
        )
        package = ".".join(path.parent.relative_to(SRC_ROOT).parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        agent_modules[name] = path
        agent_imports[name] = tuple(_imports(tree, package))

    agent_direct: dict[str, set[str]] = {name: set() for name in agent_modules}
    agent_expanded: dict[str, set[str]] = {name: set() for name in agent_modules}
    for name, entries in agent_imports.items():
        for entry in entries:
            target = entry.target if entry.target in agent_modules else entry.source
            if target in agent_modules:
                agent_expanded[name].add(target)
                if entry.top_level:
                    agent_direct[name].add(target)

    for graph in (agent_direct, agent_expanded):
        cycles = _cyclic_components(graph)
        assert not cycles, _gate(map(str, cycles), cycle_fix, GATE_RULE)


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
    layer_fix = (
        "list each top-level package in exactly one LAYERS tuple and in the layer "
        "table of specs/architecture.md. Remove names of deleted packages"
    )
    unlisted = sorted((present | {"agent"}) ^ LAYER_OF.keys())
    assert not unlisted, _gate(unlisted, layer_fix, LAYER_RULE)
    assert sum(map(len, LAYERS)) == len(LAYER_OF), _gate(
        ["A package appears in more than one LAYERS tuple."], layer_fix, LAYER_RULE
    )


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
    layer_fix = (
        "depend on a protocol in a lower layer, or register a callback hook "
        "(see nika.execution.sandbox_hooks). Do not add entries to "
        "KNOWN_UPWARD_IMPORTS or remove entries from PACKAGE_FORBIDDEN_IMPORTS"
    )
    assert not violations, _gate(violations, layer_fix, LAYER_RULE)
    assert upward == KNOWN_UPWARD_IMPORTS, _gate(
        map(str, KNOWN_UPWARD_IMPORTS - upward),
        "remove these unused entries from KNOWN_UPWARD_IMPORTS",
        LAYER_RULE,
    )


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
    assert not frozen, _gate(
        frozen,
        "call the state path function inside the function that uses the path. "
        "Do not call it at module level, in a class body, or in a default argument",
        GATE_RULE,
    )


def test_import_time_calls_include_defaults_and_class_bodies() -> None:
    tree = ast.parse(
        "A = f1()\nclass C:\n    x = f2()\n    def m(self, a=f3()):\n        f4()\n"
        "y = lambda: f5()\n"
    )
    assert [ast.unparse(c.func) for c in _import_time_calls(tree)] == ["f1", "f2", "f3"]


# Reviewed host home and /tmp references in src/nika/: relative path -> max count.
# Most are paths inside lab containers. Counts only go down.
HOST_PATH_BASELINE: dict[str, int] = {
    "agents/plugins.py": 2,
    "agents/sandbox/e2b/backend.py": 1,
    "agents/sandbox/manager.py": 1,
    "agents/sandbox/sbx/proxy.py": 3,
    "benchmark_engine/container.py": 1,
    "cli/commands/agent.py": 1,
    "cli/commands/observability.py": 1,
    "config.py": 3,
    "failures/forwarding_encapsulation_policy/icmp_probes.py": 1,
    "failures/forwarding_encapsulation_policy/p4_runtime_probes.py": 4,
    "failures/forwarding_encapsulation_policy/switch_internal_corruption_bpf.py": 1,
    "failures/link_interface/p4_gateway.py": 1,
    "failures/service_networking/gateway_helpers.py": 1,
    "failures/service_networking/nat_probes.py": 2,
    "failures/support/p4_runtime.py": 2,
    "inspect/catalog.py": 1,
    "net_env/campus_lan/capabilities.py": 1,
    "net_env/dc_clos/containerlab.py": 1,
    "net_env/isp/kathara/lab.py": 1,
    "net_env/p4_dc_gateway/symptom_probes.py": 4,
    "net_env/sdn_l3_clos/symptom_probes.py": 1,
    "net_env/utils/k8s_workload_cache.py": 1,
    "net_env/utils/kathara/docker_files/docker_images.py": 1,
    "net_env/utils/kathara/p4_fabric.py": 5,
    "net_env/utils/kathara/p4rt_manager.py": 3,
    "remote/engines.py": 1,
    "runtime/shared/shell.py": 1,
    "service/kathara/bmv2_api.py": 1,
    "service/lab/iosxr_api.py": 1,
    "service/lab/k8s_api.py": 1,
    "service/lab/od_flows.py": 1,
    "service/packet_capture/artifact.py": 1,
    "service/packet_capture/capture_backend.py": 2,
    "service/pingmesh/engine.py": 1,
    "telemetry/pingmesh.py": 1,
    "traffic/burst.py": 2,
    "workflows/benchmark/profile_validation.py": 1,
    "workflows/eval/clean.py": 1,
}
_HOME_DIRS = ("~/.cache", "~/.local", "~/.config")


def _host_paths(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield host home lookups and literal /tmp or ~/.cache-style paths."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            owner_name = owner.id if isinstance(owner, ast.Name) else ""
            owner_name = owner.attr if isinstance(owner, ast.Attribute) else owner_name
            if node.func.attr == "home" and owner_name == "Path":
                yield node.lineno, "Path.home()"
            elif node.func.attr == "expanduser":
                yield node.lineno, "expanduser()"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text == "/tmp" or text.startswith(("/tmp/", *_HOME_DIRS)):
                yield node.lineno, repr(text[:40])


def test_host_path_visitor_finds_home_and_tmp_paths() -> None:
    tree = ast.parse(
        "a = Path.home()\nb = pathlib.Path.home()\nc = os.path.expanduser(x)\n"
        "d = p.expanduser()\ne = '/tmp/x'\nf = f'/tmp/{y}'\ng = '~/.cache/n'\n"
        "h = '/tmpfs'\ni = 'see /tmp/x'\nj = home()\n"
    )
    assert sorted(line for line, _ in _host_paths(tree)) == [1, 2, 3, 4, 5, 6, 7]


def test_host_path_hygiene_ratchet(sources) -> None:
    counts: dict[str, list[str]] = {}
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for line, what in _host_paths(tree):
            rel = path.relative_to(ROOT).as_posix()
            counts.setdefault(rel, []).append(f"{line}: {what}")
    grown = [
        f"src/nika/{rel} has {len(hits)} host paths (baseline "
        f"{HOST_PATH_BASELINE.get(rel, 0)}): {sorted(hits)}"
        for rel, hits in counts.items()
        if len(hits) > HOST_PATH_BASELINE.get(rel, 0)
    ]
    assert not grown, _gate(
        grown,
        "use runtime_dir() or cache_dir() from nika.config instead of host home "
        f"or /tmp paths. {SHRINK_ONLY} to HOST_PATH_BASELINE",
        "specs/architecture.md",
    )
    _warn_stale(
        "HOST_PATH_BASELINE",
        (
            f"{rel} (baseline {limit}, found {len(counts.get(rel, []))})"
            for rel, limit in HOST_PATH_BASELINE.items()
            if len(counts.get(rel, [])) < limit
        ),
    )


def test_source_files_stay_modular(sources) -> None:
    oversized = {
        str(path.relative_to(ROOT)): source.lines
        for path, source in sources.items()
        if source.lines >= MAX_SOURCE_LINES
    }
    assert not oversized, _gate(
        (f"{rel} has {lines} lines" for rel, lines in oversized.items()),
        f"split each file by responsibility into modules under {MAX_SOURCE_LINES} "
        "lines. Do not raise MAX_SOURCE_LINES",
        GATE_RULE,
    )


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
    assert not violations, _gate(
        violations,
        "export a public name from the owning package, or move the caller into "
        "that package",
        GATE_RULE,
    )


def _same_package(path: Path, module: str) -> bool:
    package = ".".join(path.relative_to(SRC_ROOT).parent.parts)
    return module == package or module.rpartition(".")[0] == package


def _is_private_attr_name(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _annotation_names_failure(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == "Failure":
            return True
        if isinstance(child, ast.Attribute) and child.attr == "Failure":
            return True
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "Failure" in child.value
        ):
            return True
    return False


class _PrivateFailureAttrVisitor(ast.NodeVisitor):
    """Detect private attribute accesses on ``failure`` values."""

    def __init__(self) -> None:
        self._stack: list[set[str]] = [{"failure"}]
        self.violations: list[tuple[int, str, str]] = []

    @property
    def _failure_names(self) -> set[str]:
        return self._stack[-1]

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        names = set(self._failure_names)
        args = node.args
        all_args = [
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            *([args.vararg] if args.vararg else []),
            *([args.kwarg] if args.kwarg else []),
        ]
        for arg in all_args:
            if arg.arg == "failure" or _annotation_names_failure(arg.annotation):
                names.add(arg.arg)
        self._stack.append(names)
        self.generic_visit(node)
        self._stack.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            _is_private_attr_name(node.attr)
            and isinstance(node.value, ast.Name)
            and node.value.id in self._failure_names
        ):
            self.violations.append((node.lineno, node.value.id, f".{node.attr}"))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == "__dict__"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id in self._failure_names
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
            and _is_private_attr_name(node.slice.value)
        ):
            self.violations.append(
                (node.lineno, node.value.value.id, f".__dict__[{node.slice.value!r}]")
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        if (
            isinstance(fn, ast.Name)
            and fn.id in {"getattr", "setattr", "hasattr", "delattr"}
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in self._failure_names
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and _is_private_attr_name(node.args[1].value)
        ):
            self.violations.append(
                (node.lineno, node.args[0].id, f"{fn.id}({node.args[1].value!r})")
            )
        elif (
            isinstance(fn, ast.Attribute)
            and fn.attr in {"get", "pop", "setdefault"}
            and isinstance(fn.value, ast.Attribute)
            and fn.value.attr == "__dict__"
            and isinstance(fn.value.value, ast.Name)
            and fn.value.value.id in self._failure_names
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _is_private_attr_name(node.args[0].value)
        ):
            self.violations.append(
                (
                    node.lineno,
                    fn.value.value.id,
                    f".__dict__.{fn.attr}({node.args[0].value!r})",
                )
            )
        self.generic_visit(node)


def test_private_failure_attr_visitor_catches_direct_and_typed_access() -> None:
    source = (
        "def f(failure, problem: Failure):\n"
        "    _ = failure._audit\n"
        "    _ = getattr(failure, '_state', None)\n"
        "    _ = failure.__dict__.setdefault('_cache', {})\n"
        "    _ = problem._secret\n"
        "    _ = failure.__class__\n"
        "    _ = failure.public_ok\n"
    )
    visitor = _PrivateFailureAttrVisitor()
    visitor.visit(ast.parse(source))
    assert visitor.violations == [
        (2, "failure", "._audit"),
        (3, "failure", "getattr('_state')"),
        (4, "failure", ".__dict__.setdefault('_cache')"),
        (5, "problem", "._secret"),
    ]


def test_top_level_imports_include_try_and_if_but_not_type_checking() -> None:
    tree = ast.parse(
        "import a\n"
        "try:\n"
        "    import b\n"
        "except ImportError:\n"
        "    import c\n"
        "if True:\n"
        "    import d\n"
        "if TYPE_CHECKING:\n"
        "    import e\n"
        "else:\n"
        "    import f\n"
        "def fn():\n"
        "    import g\n"
    )
    top = {entry.source for entry in _imports(tree, "nika") if entry.top_level}
    assert top == {"a", "b", "c", "d", "f"}


def test_no_private_failure_attribute_access_outside_failures(sources) -> None:
    """Private ``failure._*`` attributes stay inside concrete failure domains.

    Both external packages and shared ``nika.failures.support`` helpers must
    use public failure attributes (such as ``failure.audit_state``) or explicit
    parameters rather than reaching into private ``failure._*`` state.
    """
    violations = []
    for path in sorted(sources):
        rel = path.relative_to(ROOT)
        if rel.parts[0] == "failures" and not (
            len(rel.parts) > 1 and rel.parts[1] == "support"
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _PrivateFailureAttrVisitor()
        visitor.visit(tree)
        for lineno, var_name, access in visitor.violations:
            violations.append(f"{rel}:{lineno} accesses {var_name}{access}")
    assert not violations, _gate(
        violations,
        "read a public Failure attribute such as failure.audit_state, or pass the "
        "value as an explicit parameter",
        "specs/fault-lifecycle.md",
    )


def test_scenario_capabilities_use_closed_vocabulary() -> None:
    """All scenario and failure capability tags belong to ``ScenarioCapability``."""
    from nika.failures.registry import failure_classes
    from nika.net_env.capabilities import ScenarioCapability
    from nika.net_env.net_env_pool import list_all_net_envs

    valid = frozenset(ScenarioCapability)
    declared_by_scenarios: set[str] = set()
    bad_scenarios: list[str] = []
    for name, spec in sorted(list_all_net_envs().items()):
        for tag in sorted(spec.capabilities):
            declared_by_scenarios.add(tag)
            if tag not in valid:
                bad_scenarios.append(f"{name}.capabilities: {tag!r}")
        for variant, tags in sorted((spec.variant_capabilities or {}).items()):
            for tag in sorted(tags):
                declared_by_scenarios.add(tag)
                if tag not in valid:
                    bad_scenarios.append(
                        f"{name}.variant_capabilities[{variant!r}]: {tag!r}"
                    )
    vocab_fix = (
        "use a ScenarioCapability member from nika.net_env.capabilities, or add "
        "the new tag to ScenarioCapability"
    )
    assert not bad_scenarios, _gate(bad_scenarios, vocab_fix, BOUNDARY_RULE)

    bad_failures: list[str] = []
    orphan_failures: list[str] = []
    for name, cls in sorted(failure_classes().items()):
        for tag in sorted(cls.required_scenario_capabilities):
            if tag not in valid:
                bad_failures.append(f"{name}: {tag!r}")
            elif tag not in declared_by_scenarios:
                orphan_failures.append(f"{name}: {tag!r}")
    assert not bad_failures, _gate(bad_failures, vocab_fix, BOUNDARY_RULE)
    assert not orphan_failures, _gate(
        orphan_failures,
        "declare the capability on the NetEnvSpec that supports it, or remove it "
        "from required_scenario_capabilities",
        BOUNDARY_RULE,
    )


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
    assert not violations, _gate(
        violations,
        "move the shared logic into nika.failures.support or nika.probes",
        BOUNDARY_RULE,
    )


# Reviewed imports between concrete failure domains: importer -> imported modules.
REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS: dict[str, set[str]] = {}


def test_concrete_failures_do_not_import_each_other(sources) -> None:
    """A concrete failure domain imports no other domain.

    Shared helpers live in ``nika.failures.support`` or ``nika.failures.rca``,
    which import no concrete domain. Helpers inside one domain stay private to it.
    """
    failures = ROOT / "failures"
    domains = {
        path.name
        for path in failures.iterdir()
        if path.is_dir() and path.name not in FAILURE_SHARED_PACKAGES
    }
    found: dict[str, set[str]] = {}
    violations = []
    for path in sorted(failures.rglob("*.py")):
        rel = path.relative_to(failures)
        if len(rel.parts) < 2:
            continue  # Framework modules such as registry.py load every domain.
        own = rel.parts[0] if rel.parts[0] in domains else None
        for entry in sources[path].imports:
            parts = entry.target.split(".")
            if parts[:2] != ["nika", "failures"] or len(parts) < 3:
                continue
            if parts[2] not in domains or parts[2] == own:
                continue
            base = entry.source if entry.source.count(".") >= 3 else entry.target
            module = ".".join(base.split(".")[:4])
            found.setdefault(rel.as_posix(), set()).add(module)
            if module not in REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS.get(
                rel.as_posix(), set()
            ):
                violations.append(f"failures/{rel}:{entry.line} imports {module}")
    assert not violations, _gate(
        violations,
        "move the shared helper into nika.failures.support and import it from "
        f"both domains. {SHRINK_ONLY} to REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS",
        "AGENTS.md",
    )
    _warn_stale(
        "REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS",
        (
            f"{rel}: {module}"
            for rel, modules in REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS.items()
            for module in modules - found.get(rel, set())
        ),
    )


def test_shared_code_does_not_depend_on_concrete_scenarios(sources) -> None:
    """Only a scenario itself may import from or branch on a concrete scenario.

    Shared framework code and concrete failures reach scenarios through the
    registry, ``NetEnvSpec`` capabilities, ``NetworkEnvBase`` methods, and
    typed protocols in ``nika.net_env.capabilities``.
    """
    from nika.net_env.net_env_pool import list_all_net_envs

    packages = {path.parent.name for path in (ROOT / "net_env").glob("*/scenario.py")}
    assert packages, "Expected scenario packages"
    names = packages | set(list_all_net_envs())
    prefixes = {f"{pkg}_" for pkg in packages} | {f"{pkg}/" for pkg in packages}
    # Release families are declared data; the welcome screen draws sample labs.
    declares_names = {"release/splits.py", "tui/art.py"}

    violations = []
    scanned: set[str] = set()
    for path, source in sources.items():
        rel = path.relative_to(ROOT)
        owner = None
        if (
            rel.parts[0] == "net_env"
            and len(rel.parts) > 2
            and rel.parts[1] in packages
        ):
            owner = rel.parts[1]
        for item in source.imports:
            parts = item.target.split(".")
            if (
                parts[:2] == ["nika", "net_env"]
                and len(parts) > 2
                and parts[2] in packages - {owner}
            ):
                violations.append(f"{rel}:{item.line} imports {item.target}")
        if owner is None and rel.as_posix() not in declares_names:
            scanned.add(rel.parts[0])
            tree = ast.parse(path.read_text(encoding="utf-8"))
            tag_constants: set[int] = set()
            for assign in ast.walk(tree):
                if isinstance(assign, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "TAGS" for t in assign.targets
                ):
                    for child in ast.walk(assign.value):
                        if isinstance(child, ast.Constant) and child.value == "isp":
                            tag_constants.add(id(child))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                    continue
                if id(node) in tag_constants:
                    continue
                if node.value in names:
                    violations.append(
                        f"{rel}:{node.lineno} names scenario {node.value!r}"
                    )
                elif node.value in prefixes:
                    violations.append(
                        f"{rel}:{node.lineno} checks scenario prefix {node.value!r}"
                    )
    assert {"probes", "validation", "workflows"} <= scanned, SCAN_SCOPE
    assert not violations, _gate(violations, NAME_FIX, BOUNDARY_RULE)


def test_shared_code_does_not_name_concrete_failures(sources) -> None:
    """Only concrete failure modules may name or dispatch on concrete failures.

    Shared framework code and scenarios reach failures through the registry,
    ``Failure`` class attributes, and declared capabilities rather than
    hard-coded IDs.
    """
    from nika.failures.registry import failure_names

    names = set(failure_names())
    assert names, "Expected registered failure names"
    allowed_shared: dict[str, set[str]] = {
        # Fallback fault ID when a mock session has no candidate ontology.
        "agents/mock/mock_agent.py": {"link_down"},
        # Validation experiment fixtures declaring an expected fault check.
        "net_env/dc_clos/experiment.py": {"bgp_missing_route_advertisement"},
        "net_env/isp/validation/design.py": {"link_down"},
        "net_env/isp/validation/experiments.py": {"link_down"},
        # Structured change-log action label for host-peer link admin-down.
        "runtime/shared/host_tc.py": {"link_down"},
        # Scenario validator injects link_down to verify failover and recovery.
        "workflows/validation/scenario.py": {"link_down"},
    }

    violations = []
    seen_allowed: dict[str, set[str]] = {}
    scanned: set[str] = set()
    for path in sources:
        rel = path.relative_to(ROOT)
        if (
            rel.parts[0] == "failures"
            and len(rel.parts) > 2
            and rel.parts[1] not in FAILURE_SHARED_PACKAGES
        ):
            continue
        scanned.add(rel.parts[0])
        rel_key = rel.as_posix()
        permitted = allowed_shared.get(rel_key, set())
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in names
            ):
                if node.value in permitted:
                    seen_allowed.setdefault(rel_key, set()).add(node.value)
                else:
                    violations.append(
                        f"{rel}:{node.lineno} names failure {node.value!r}"
                    )
    assert {"probes", "validation", "workflows"} <= scanned, SCAN_SCOPE
    assert not violations, _gate(violations, NAME_FIX, BOUNDARY_RULE)
    assert seen_allowed == allowed_shared, _gate(
        (
            f"{rel} no longer names {sorted(names - seen_allowed.get(rel, set()))}"
            for rel, names in allowed_shared.items()
            if names != seen_allowed.get(rel, set())
        ),
        "remove these stale entries from allowed_shared",
        BOUNDARY_RULE,
    )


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
    counts: dict[str, int] = {}
    lines_by_file: dict[str, list[int]] = {}
    for source in sources.values():
        for rel, _scope, _called, lineno in source.dynamic:
            counts[rel] = counts.get(rel, 0) + 1
            lines_by_file.setdefault(rel, []).append(lineno)

    unreviewed = [
        f"{rel}:{lines_by_file[rel]} dynamic imports "
        f"(found {count}, expected {REVIEWED_DYNAMIC_IMPORTS.get(rel, 0)})"
        for rel, count in sorted(counts.items())
        if count > REVIEWED_DYNAMIC_IMPORTS.get(rel, 0)
    ]
    stale = [
        f"{rel} (expected {expected}, found {counts.get(rel, 0)})"
        for rel, expected in sorted(REVIEWED_DYNAMIC_IMPORTS.items())
        if counts.get(rel, 0) < expected
    ]
    assert not unreviewed, _gate(
        unreviewed,
        "use a static import or a registry entry. A maintainer reviews each new "
        f"dynamic import site. {SHRINK_ONLY} to REVIEWED_DYNAMIC_IMPORTS",
        GATE_RULE,
    )
    assert not stale, _gate(
        stale, "lower or remove these REVIEWED_DYNAMIC_IMPORTS entries", GATE_RULE
    )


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

import nika.execution.grading

grading_forbidden = {
    "nika.evaluation.result_log",
    "nika.agents.sandbox.model_calls",
} & set(sys.modules)
assert not grading_forbidden, (
    f"import nika.execution.grading pulled forbidden modules: {sorted(grading_forbidden)}"
)
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, _gate(
        [f"Cold-import probe failed:\n{result.stdout}\n{result.stderr}"],
        "move the heavy import into the function that uses it, or behind a lazy "
        "module attribute",
        GATE_RULE,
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
    assert not violations, _gate(
        violations,
        "keep the bundled agent SDK free of nika imports. Move shared constants "
        "into agent.runtime.contract",
        GATE_RULE,
    )


def _names(text: str) -> set[str]:
    return set(text.split())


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
    "nika.task_identity": _names(
        "benchmark_option_id benchmark_row_fingerprint describe_task_payload "
        "index_rows_by_task_id parse_task_selector sanitize_token "
        "task_catalog_entry task_grid_sha256 task_id_for_row task_id_matches_pair "
        "task_label"
    ),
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
        "ensure_routing_failure_check_resolver_registered",
        "interface_on",
    },
    "nika.probes": _names(
        "BGP_SLACK_SEC CommandResult HttpDownloadStats IGP_WAIT_SEC POLL_SEC "
        "PingStats TcpSocketStats VerifyCollection VerifyCommand bgp_neighbors "
        "build_lab_verify_result build_verify_result collect_verify_commands "
        "default_route_via exec_for_discovery exec_or_empty "
        "frr_bgp_established_peers frr_isis_neighbors frr_ospf_full_router_ids "
        "host_addresses host_has_ipv4 http_body_time_ms http_command "
        "http_download_stats http_ok http_time_ms iperf_tcp_metrics "
        "iperf_throughput_bps link_up load_json median_float median_throughput_bps "
        "mesh_ping_command nodes_deployed normalize_prefix ospf_neighbors "
        "parse_ping_stats parse_tcp_socket_stats ping_command ping_df_probe "
        "ping_mtu_blackhole ping_ok ping_stats ping_unreachable primary_ipv4 "
        "process_running route_query service_active srl_bgp_established_peers "
        "start_iperf3_server stop_iperf3_server tcp_socket_stats vtysh_exec"
    ),
    "nika.release": _names(
        "BENCHMARK_ID BENCHMARK_ID_ALIASES BenchmarkRelease CLASS_CLAB CLASS_K8S "
        "CLASS_LARGE CLASS_LIGHT DEFAULTS_V1 DEFAULT_RELEASE_VERSION "
        "EngineProvenance FrontendProvenance HEAVY_CLASSES HostProvenance "
        "OFFICIAL_REPO OfficialReleaseUnavailable Provenance RELEASES_DIR "
        "RELEASE_ACCESS_ROLE RELEASE_MANIFEST_FILE REQUIRED_SPLIT_BACKENDS "
        "REQUIRED_SPLIT_FAMILIES REQUIRED_SPLIT_SCALES RESOURCES_V1 "
        "RUN_CONFIG_FILENAME ReleaseDrift ReleaseError ReleaseReference "
        "ReleaseSource ResourceClass SCHEMA_VERSION SCHEMA_VERSIONS SCORING "
        "SUBMISSION_MODES SplitName TOOLS_V1 VALID_SPLITS build_provenance "
        "check_schema_version collect_images_for_cases collect_images_for_scenarios "
        "describe_drift ensure_release_images freeze_release freeze_split_release "
        "list_releases load_reference_release load_release load_release_at "
        "load_release_from_dir load_run_record merge_run_config normalize_split "
        "normalize_version_selector official_release_drift parse_release_ref "
        "pinned_run_engine read_git_commit release_drift release_tag releases_dir "
        "resolve_release_commit resolve_release_dir resource_class_for_row "
        "run_results_fields verify_dev_test_isolation verify_engine "
        "verify_local_release_tasks verify_task_list write_release_manifest"
    ),
    "nika.execution": _names(
        "PreparedFailure PresenceWatch ScheduleError SessionScheduler "
        "cancel_session_schedule cleanup_session_sandbox close_session generic_eval "
        "grade_trial inject_failure inject_prepared_failure list_session_containers "
        "list_sessions prepare_failure scheduler_for session_net_env start_net_env "
        "wipe_all_containerlab_labs wipe_kathara_labs"
    ),
    "nika.benchmark_engine.protocol": _names(
        "API_VERSION API_VERSIONS ATTEMPT_FENCED_HEADER AccessPolicy AgentAccess "
        "AgentEndpoints AgentTask ENGINE_TOKEN_HEADER EngineCapabilities "
        "EngineDescription EngineError FailureOutcome FaultCheck GatewayRequest "
        "HostInfo LifecycleProtocol RESERVED_METRIC_KEYS Resource ResourceClass "
        "SCORE_STATUSES SUMMARY_METADATA_COLUMNS SUPPORTED_API_VERSIONS "
        "ScheduleOperation ScoreStatus ScoreValue Scores TRACE_KEYS TaskInfo "
        "TaskList TrialHandle TrialRequest TrialState TrialStatus TrialStopStatus "
        "UnsupportedContractVersion extract_trial_metrics negotiate_api_version "
        "require_supported"
    ),
    "agent": {"CONTRACT_VERSION", "DiagnosisAgent", "__version__"},
    "agent.base": {
        "DiagnosisAgent",
        "max_steps_report",
        "print_phase",
        "run_submission_phase",
    },
    "agent.protocols": {"DIAGNOSIS", "PHASES", "SUBMISSION"},
    "agent.runtime.contract": _names(
        "CONTRACT_VERSION DEEPSEEK_ANTHROPIC_BASE_URL DEEPSEEK_OPENAI_BASE_URL "
        "DiagnosisReport ENV_ANTHROPIC_API_KEY ENV_ANTHROPIC_AUTH_TOKEN "
        "ENV_ANTHROPIC_BASE_URL ENV_CLAUDE_CODE_OAUTH_TOKEN ENV_DEEPSEEK_API_KEY "
        "ENV_DEEPSEEK_BASE_URL ENV_HOST_MODEL_BUDGET ENV_OPENAI_API_KEY "
        "ENV_OPENAI_BASE_URL ENV_WORKSPACE ERROR_PREFIX MESSAGES_FILENAME "
        "REASONING_EFFORT_LEVELS REPORT_FILENAME RUNTIME_ENV_FILENAME "
        "SESSION_HEADER SESSION_TOKEN_HEADER SKILLS_DIRNAME "
        "SUBMISSION_CONTEXT_FILENAME SUBMISSION_SERVER SUPPORTED_PROVIDERS "
        "SubmissionContext TASK_FILENAME TEST_SKILL_NAME UNAUTHENTICATED_API_KEY "
        "filter_phase_servers is_report_text is_text_map normalize_usage"
    ),
    "agent.submission": {"submit_with_agent_model"},
}


API_FIX = (
    "change __all__ and PUBLIC_API_EXPECTATIONS in the same commit, and classify "
    "the public API change under VERSIONING.md"
)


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
        assert isinstance(exported, list), _gate(
            [f"{module_name} does not define __all__ as a list."], API_FIX, API_RULE
        )
        assert len(exported) == len(set(exported)), _gate(
            [f"{module_name}.__all__ contains duplicate names."], API_FIX, API_RULE
        )
        drift = sorted(set(exported) ^ expected)
        assert not drift, _gate(
            [f"{module_name}.__all__ differs from the contract by {drift}."],
            API_FIX,
            API_RULE,
        )
        unresolved = [symbol for symbol in exported if not hasattr(mod, symbol)]
        assert not unresolved, _gate(
            [f"{module_name}.__all__ lists unresolved names {unresolved}."],
            API_FIX,
            API_RULE,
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
    from agent import DiagnosisAgent
    from nika.engine_protocol import LifecycleProtocol
    from nika.failures import Failure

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
    actual = {
        name: _call_shape(method)
        for name, method in vars(LifecycleProtocol).items()
        if not name.startswith("_") and callable(method)
    }
    assert actual == lifecycle, _gate(
        [f"LifecycleProtocol is {actual}."], API_FIX, API_RULE
    )

    signatures = {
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
        shape = _call_shape(function)
        assert shape == expected, _gate(
            [f"{function.__qualname__}{shape} differs from {expected}."],
            API_FIX,
            API_RULE,
        )


def test_registered_failure_lifecycle_signatures() -> None:
    # Failure declares the hooks, but their implementations live on subclasses.
    from nika.failures.registry import failure_classes

    failures = failure_classes()
    assert failures
    wrong = [
        f"{name}.{hook}{_call_shape(getattr(failure, hook))}"
        for name, failure in failures.items()
        for hook in ("inject_fault", "verify_fault", "recover_fault")
        if _call_shape(getattr(failure, hook)) != "(self, params)"
    ]
    assert not wrong, _gate(
        wrong,
        "define each lifecycle hook as (self, params) and read options from params",
        "specs/fault-lifecycle.md",
    )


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

    fix = _gate(
        [],
        "keep the provider sets in agent.runtime.contract, "
        "nika.run_config.providers, and nika.agents.registry identical",
        API_RULE,
    )
    assert SUPPORTED_PROVIDERS == sdk_contract.SUPPORTED_PROVIDERS, fix
    assert HOST_ALL_PROVIDERS == REGISTRY_ALL_PROVIDERS, fix
    assert HOST_ALL_PROVIDERS == frozenset(sdk_contract.SUPPORTED_PROVIDERS), fix

    registry_by_id = {spec.id: spec for spec in BUILTIN_AGENTS}
    assert set(BUILTIN_AGENT_PROVIDERS) == set(registry_by_id), fix
    for agent_id, spec in registry_by_id.items():
        expected = spec.providers if spec.requires_provider else None
        assert BUILTIN_AGENT_PROVIDERS[agent_id] == expected, f"{agent_id}\n{fix}"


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
    oracle_fix = (
        "import only module paths that exist in the pinned 0.2.0 engine, because "
        "_oracle_worker.py runs inside pinned release engine containers"
    )
    assert not bad, _gate(
        (f"_oracle_worker.py:{ln} imports {t}" for ln, t in bad),
        oracle_fix,
        "VERSIONING.md",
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
    assert not unexpected, _gate(
        [f"_oracle_worker.py imports {sorted(unexpected)} outside the allowlist."],
        oracle_fix,
        "VERSIONING.md",
    )
    assert expected_020_unconditional <= nika_imports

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
        assert not missing_in_020, _gate(
            [f"0.2.0 ({pin}) lacks _oracle_worker modules {missing_in_020}."],
            oracle_fix,
            "VERSIONING.md",
        )
