"""Troubleshooting agents and the runtime they share inside their sandbox."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.base import DiagnosisAgent
    from agent.runtime.contract import CONTRACT_VERSION

__version__ = "1.0.0"

_EXPORTS: dict[str, tuple[str, str]] = {
    "CONTRACT_VERSION": ("agent.runtime.contract", "CONTRACT_VERSION"),
    "DiagnosisAgent": ("agent.base", "DiagnosisAgent"),
}

__all__ = ["CONTRACT_VERSION", "DiagnosisAgent", "__version__"]


def __getattr__(name: str) -> Any:
    """Resolve top-level public API symbols lazily."""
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
