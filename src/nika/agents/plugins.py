"""Agents developed outside the NIKA source tree.

NIKA resolves an external agent in two ways:

* ``nika agent add <dir>`` records the directory of a project that ships a
  ``nika-agent.yaml`` manifest in the user registry (``config/agents.yaml``).
* ``-a module:Class`` names an agent class that NIKA's interpreter can find
  (e.g. through ``PYTHONPATH``), with default settings.

Either way the agent runs in its own sandbox, like the built-in agents: NIKA
copies the project into the sandbox workspace and installs its dependencies
there, never into NIKA's environment.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import os
import platform
import re
import shutil
import tokenize
import tomllib
from pathlib import Path
from typing import Any, Literal

import yaml
from packaging.specifiers import SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nika.agents.registry import ALL_PROVIDERS, BUILTIN_AGENTS, AgentSpec, Provider
from nika.agents.sandbox.wheels import check_requires_python, checked_packages
from nika.utils.locks import host_file_lock
from nika.utils.yaml_io import load_yaml, write_text_atomic

MANIFEST_FILENAME = "nika-agent.yaml"
ignore_project_files = shutil.ignore_patterns(
    MANIFEST_FILENAME,
    ".env",
    ".env.*",
    "results",
    ".nika_cache",
    ".venv",
    ".git",
    "__pycache__",
    "*.pyc",
)
ENV_AGENTS_FILE = "NIKA_AGENTS_FILE"
DEFAULT_AGENTS_FILE_REL = Path("config") / "agents.yaml"

_CLASS_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_BUILTIN_IDS = frozenset(spec.id for spec in BUILTIN_AGENTS)
# Requirement set every external agent gets (see nika.agents.sandbox.wheels).
EXTERNAL_AGENT_REQUIREMENTS = "langgraph"


class SandboxDefinition(BaseModel):
    """How to install an external agent into its sandbox.

    NIKA keeps the network policy, credentials, and phase boundary; the agent
    only declares its sandbox template, what to install, and which extra hosts
    (e.g. its LLM endpoint) it must reach.
    """

    model_config = ConfigDict(extra="forbid")

    base: Literal["shell", "claude", "codex"] = Field(
        default="shell",
        description="Sandbox template: shell, or one with the Claude/Codex CLI.",
    )
    # pip requirement specifiers, installed from PyPI after NIKA's pinned
    # ``langgraph`` set; default: the project's [project].dependencies.
    install: list[str] | None = None
    # Hosts the sandbox may reach while it is prepared, before the agent starts.
    egress: list[str] = Field(default_factory=list)


class AgentManifest(BaseModel):
    """Contents of ``nika-agent.yaml``."""

    model_config = ConfigDict(
        extra="forbid", validate_by_name=True, validate_by_alias=True
    )

    id: str
    class_path: str = Field(alias="class")
    providers: list[Provider] = Field(default_factory=lambda: sorted(ALL_PROVIDERS))
    credential_family: Literal["openai", "anthropic"] = "openai"
    subscription: bool = False
    supports_max_tokens: bool = True
    default_model: str | None = None
    sandbox: SandboxDefinition | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not _AGENT_ID_RE.fullmatch(value):
            raise ValueError(
                "use lowercase letters, digits, '.', '_' or '-' (e.g. 'nooa')"
            )
        if value in _BUILTIN_IDS:
            raise ValueError(f"{value!r} is a built-in NIKA agent")
        if value.startswith("custom."):
            raise ValueError("ids starting with 'custom.' name src/agent/custom files")
        return value

    @field_validator("class_path")
    @classmethod
    def _check_class_path(cls, value: str) -> str:
        if not _CLASS_RE.fullmatch(value):
            raise ValueError("expected 'module.path:ClassName'")
        return value


def load_manifest(path: str | Path) -> AgentManifest:
    """Read ``nika-agent.yaml`` from a project directory or a manifest path."""
    path = Path(path).expanduser()
    manifest_path = path / MANIFEST_FILENAME if path.is_dir() else path
    if not manifest_path.is_file():
        raise FileNotFoundError(f"No {MANIFEST_FILENAME} found at {path}")
    return AgentManifest.model_validate(_read_yaml(manifest_path))


def _read_yaml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        data = load_yaml(text)
    except Exception:  # noqa: BLE001 - SafeLoader may raise from type constructors
        # SafeLoader can also raise exceptions from built-in type constructors.
        raise ValueError(f"Invalid YAML in {path}") from None
    if data is not None and not isinstance(data, dict):
        raise ValueError(f"Expected a YAML mapping in {path}")
    return data or {}


def agents_file() -> Path:
    """User registry written by ``nika agent add`` (gitignored under config/)."""
    if override := os.environ.get(ENV_AGENTS_FILE, "").strip():
        return Path(override).expanduser().resolve()
    from nika.config import REPO_ROOT

    return (REPO_ROOT / DEFAULT_AGENTS_FILE_REL).resolve()


def read_registered_agents() -> dict[str, dict[str, Any]]:
    """Return ``{agent_id: {"path": ...}}`` from the user registry."""
    path = agents_file()
    if not path.is_file():
        return {}
    entries = _read_yaml(path).get("agents", {})
    if not isinstance(entries, dict) or not all(
        isinstance(key, str) for key in entries
    ):
        raise ValueError(f"Expected an agents mapping in {path}")
    return entries


def update_registration(agent_id: str, project: Path | None) -> None:
    """Publish one add or removal without losing concurrent registrations."""
    path = agents_file()
    with host_file_lock(path.with_name(f".{path.name}.lock")):
        agents = read_registered_agents()
        if project is not None:
            agents[agent_id] = {"path": str(project)}
        elif agent_id in agents:
            del agents[agent_id]
        else:
            raise ValueError(f"No added agent named {agent_id!r}.")
        text = yaml.safe_dump({"agents": dict(sorted(agents.items()))}, sort_keys=False)
        write_text_atomic(
            path,
            "# Written by `nika agent add`; edit with `nika agent add|remove`.\n"
            + text,
        )


def import_root(project: Path, class_path: str) -> Path:
    """Directory to put on ``sys.path`` so *class_path* imports from *project*.

    Supports the flat layout (``<project>/<pkg>``) and the src layout
    (``<project>/src/<pkg>``).
    """
    top = class_path.partition(":")[0].split(".")[0]
    for root in (project, project / "src"):
        if (root / top).is_dir() or (root / f"{top}.py").is_file():
            return root
    raise ValueError(
        f"Cannot find module {top!r} in {project} or {project / 'src'}; "
        f"check `class` in {MANIFEST_FILENAME}."
    )


def check_import_root(root: Path) -> None:
    """Refuse an import root whose copy would hand NIKA's tree to the agent.

    The sandbox receives a copy of the import root, so a root that holds the
    NIKA checkout would expose its sources, ``.env``, and other sessions'
    results.
    """
    from nika.config import REPO_ROOT

    root = root.resolve()
    if root == REPO_ROOT or REPO_ROOT.is_relative_to(root) or (root / "nika").is_dir():
        raise ValueError(
            f"Agent code at {root} shares a directory with NIKA; move the agent "
            "into its own project and add it with `nika agent add`."
        )


class _Project(BaseModel):
    """PEP 621 fields used to prepare the external sandbox."""

    dependencies: list[str] = Field(default_factory=list)
    requires_python: str | None = Field(default=None, alias="requires-python")


def _load_project(directory: Path) -> _Project:
    pyproject = directory / "pyproject.toml"
    if not pyproject.is_file():
        return _Project()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = _Project.model_validate(data.get("project", {}))
        check_requires_python(project.requires_python, where="[project]")
        return project
    except ValueError as exc:
        raise ValueError(f"Invalid {pyproject}: {exc}") from exc


def parse_module(path: Path) -> ast.Module:
    """Compile without executing the harness, including module-level control flow."""
    tree = ast.parse(path.read_bytes(), filename=str(path))
    compile(tree, str(path), "exec", dont_inherit=True)
    return tree


def binds_entry(tree: ast.Module, name: str) -> bool:
    """Check direct module bindings without importing the harness."""
    for node in reversed(tree.body):
        if (
            isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return isinstance(node, ast.ClassDef)
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            (alias.asname or alias.name.partition(".")[0]) == name
            for alias in node.names
        ):
            return isinstance(node, ast.ImportFrom)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Delete)):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                if isinstance(node, ast.AnnAssign) and node.value is None:
                    continue
                return isinstance(
                    getattr(node, "value", None),
                    (ast.Name, ast.Attribute, ast.Call, ast.Subscript),
                )
    return False


def _foreign_entry(source: bytes, name: str) -> bool:
    """For a different Python grammar, inspect whole top-level logical lines."""
    line = []
    found = False
    depth = 0
    for token in tokenize.tokenize(io.BytesIO(source).readline):
        if token.type == tokenize.INDENT:
            depth += 1
        elif token.type == tokenize.DEDENT:
            depth -= 1
        elif token.type == tokenize.NEWLINE:
            if line[:2] == ["class", name]:
                found = True
            elif line[:2] == [name, "="]:
                found = len(line) > 2 and line[2] not in {"None", "False", "True"}
            elif line[:1] == ["from"] and "import" in line:
                for alias in (
                    " ".join(line[line.index("import") + 1 :]).strip("() ").split(",")
                ):
                    if alias.strip().split(" as ")[-1] == name:
                        found = True
            line.clear()
        elif not depth and token.type not in (
            tokenize.ENCODING,
            tokenize.COMMENT,
            tokenize.NL,
        ):
            line.append(token.string)
    return found


def _check_entry(root: Path, class_path: str, requires_python: str | None) -> None:
    module, _, name = class_path.partition(":")
    parts = module.split(".")
    if parts[0] == "agent":
        raise ValueError(
            "The sandbox reserves the top-level name 'agent' for its SDK. Rename the module."
        )
    base = root.joinpath(*parts)
    for path in (base / "__init__.py", base.with_suffix(".py")):
        if not path.is_file():
            continue
        if ignore_project_files(str(root), list(path.relative_to(root).parts)):
            raise ValueError(f"The sandbox excludes {path} from the project.")
        try:
            present = binds_entry(parse_module(path), name)
        except SyntaxError as exc:
            if not requires_python or platform.python_version() in SpecifierSet(
                requires_python
            ):
                raise ValueError(f"Cannot parse {path}: {exc}") from exc
            try:
                present = _foreign_entry(path.read_bytes(), name)
            except (tokenize.TokenError, SyntaxError) as error:
                raise ValueError(f"Cannot tokenize {path}: {error}") from error
        if present:
            return
        break
    raise ValueError(
        f"Cannot find {class_path!r} under {root}; check the module and class name."
    )


def _external_spec(
    root: Path, project: Path, class_path: str, manifest: AgentManifest | None = None
) -> AgentSpec:
    """Use one sandbox preflight for named projects and direct import paths."""
    check_import_root(root)
    metadata = _load_project(project)
    _check_entry(root, class_path, metadata.requires_python)
    sandbox = (manifest and manifest.sandbox) or SandboxDefinition()
    packages = metadata.dependencies if sandbox.install is None else sandbox.install
    return AgentSpec(
        id=manifest.id if manifest else class_path,
        class_path=class_path,
        import_root=str(root),
        providers=frozenset(manifest.providers) if manifest else ALL_PROVIDERS,
        credential_family=manifest.credential_family if manifest else "openai",
        subscription=manifest.subscription if manifest else False,
        supports_max_tokens=manifest.supports_max_tokens if manifest else True,
        default_model=manifest.default_model if manifest else None,
        template=sandbox.base,
        requirements=EXTERNAL_AGENT_REQUIREMENTS,
        packages=checked_packages(packages),
        requires_python=metadata.requires_python,
        egress=tuple(sandbox.egress),
        source="user" if manifest else "import path",
    )


def project_spec(project: Path) -> AgentSpec:
    """Apply the same preflight to registration and later lookups."""
    manifest = load_manifest(project)
    return _external_spec(
        import_root(project, manifest.class_path),
        project,
        manifest.class_path,
        manifest,
    )


def _registered_spec(agent_id: str, entry: dict[str, Any]) -> AgentSpec:
    path = entry.get("path") if isinstance(entry, dict) else None
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"Missing project path for agent {agent_id!r}")
    project = Path(path)
    try:
        spec = project_spec(project)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Agent {agent_id!r} is registered but {exc}; run `nika agent add` "
            "with its new location or `nika agent remove`."
        ) from exc
    if spec.id != agent_id:
        raise ValueError(
            f"{project}/{MANIFEST_FILENAME} now declares id {spec.id!r}, "
            f"not {agent_id!r}; run `nika agent add` again."
        )
    return spec


def _import_path_spec(class_path: str) -> AgentSpec | None:
    """Spec of an agent named by import path, found on NIKA's ``sys.path``."""
    top = class_path.partition(":")[0].split(".")[0]
    found = importlib.util.find_spec(top)
    origin = (found.origin or "") if found is not None else ""
    if not origin or origin in ("built-in", "frozen"):
        return None
    path = Path(origin)
    root = path.parent.parent if path.name == "__init__.py" else path.parent
    project = root
    if root.name == "src" and not (root / "pyproject.toml").is_file():
        project = root.parent
    return _external_spec(root, project, class_path)


def find_external_agent_spec(agent_type: str) -> AgentSpec | None:
    """Resolve a non-built-in agent, or return ``None`` when it is unknown."""
    entries = read_registered_agents()
    if agent_type in entries:
        return _registered_spec(agent_type, entries[agent_type])
    if _CLASS_RE.fullmatch(agent_type):
        return _import_path_spec(agent_type)
    return None


def list_external_agents() -> list[tuple[str, AgentSpec | None, str]]:
    """Return ``(agent_id, spec or None, failure)`` for every added agent."""
    found: list[tuple[str, AgentSpec | None, str]] = []
    for agent_id, entry in read_registered_agents().items():
        try:
            found.append((agent_id, _registered_spec(agent_id, entry), ""))
        except ValueError as exc:
            found.append((agent_id, None, str(exc)))
    return found
