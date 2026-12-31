"""Host-side sandbox lifecycle hooks registered by :mod:`nika.agents.sandbox.backend`.

Keeps :mod:`nika.execution` free of upward imports into :mod:`nika.agents` while
allowing environment startup and session teardown to prewarm sandbox templates
and clean up orphaned agent sandboxes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol


class SandboxCleanupResultProtocol(Protocol):
    @property
    def sandbox_name(self) -> str: ...

    @property
    def removed_sandbox(self) -> bool: ...

    @property
    def removed_workspace(self) -> bool: ...

    @property
    def did_work(self) -> bool: ...


PrepareTemplatesHook = Callable[[], list[str]]
CleanupSandboxHook = Callable[
    [Mapping[str, Any] | None], SandboxCleanupResultProtocol | None
]

_prepare_templates: PrepareTemplatesHook | None = None
_cleanup_session: CleanupSandboxHook | None = None


def register_sandbox_hooks(
    *,
    prepare_templates: PrepareTemplatesHook | None = None,
    cleanup_session: CleanupSandboxHook | None = None,
) -> None:
    """Register sandbox template preparation and session cleanup callbacks."""
    global _prepare_templates, _cleanup_session
    if prepare_templates is not None:
        _prepare_templates = prepare_templates
    if cleanup_session is not None:
        _cleanup_session = cleanup_session


def prepare_sandbox_templates_hook() -> list[str]:
    """Run the registered sandbox template prewarm hook, if any."""
    if _prepare_templates is None:
        return []
    return _prepare_templates()


def is_sandbox_cleanup_registered() -> bool:
    """Return whether a host-side sandbox cleanup hook has been registered."""
    return _cleanup_session is not None


def cleanup_sandbox_for_session_hook(
    session_meta: Mapping[str, Any] | None,
) -> SandboxCleanupResultProtocol | None:
    """Run the registered sandbox session cleanup hook, if any."""
    if _cleanup_session is None:
        return None
    return _cleanup_session(session_meta)
