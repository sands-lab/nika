"""NIKA: executable benchmarks for network troubleshooting agents."""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nika.benchmark import run
    from nika.run_config.schema import RunConfig
    from nika.task import Task

try:
    __version__ = version("nika")
except PackageNotFoundError:
    __version__ = "1.0.0"

_EXPORTS: dict[str, tuple[str, str]] = {
    "RunConfig": ("nika.run_config.schema", "RunConfig"),
    "Task": ("nika.task", "Task"),
    "run": ("nika.benchmark", "run"),
}

__all__ = ["RunConfig", "Task", "__version__", "run"]


def __getattr__(name: str) -> Any:
    """Resolve top-level public API symbols lazily to keep ``import nika`` lightweight."""
    try:
        module_name, attr_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Expose lazy public exports to ``dir()`` without importing them."""
    return sorted(set(globals()) | set(__all__))
