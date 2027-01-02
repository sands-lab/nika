"""LabRuntime protocol for Kathara and Containerlab backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from nika.platforms.spec import Backend
from nika.runtime.semantic_ops import LabRuntimeSemanticMixin, SemanticOpsProtocol
from nika.utils.errors import NikaContractError
from nika.utils.errors import RuntimeCapabilityError as RuntimeCapabilityError

if TYPE_CHECKING:
    from docker.models.containers import Container


_LAB_API_FACTORY: Callable[[LabRuntime], Any] | None = None
_SEMANTIC_OPS_FACTORY: Callable[[LabRuntime], SemanticOpsProtocol] | None = None


def register_lab_api_factory(factory: Callable[[LabRuntime], Any]) -> None:
    """Register the factory backing :attr:`LabRuntime.lab_api`."""
    global _LAB_API_FACTORY
    _LAB_API_FACTORY = factory


def register_semantic_ops_factory(
    factory: Callable[[LabRuntime], SemanticOpsProtocol],
) -> None:
    """Register the composed semantic-operations adapter for :class:`LabRuntime`."""
    global _SEMANTIC_OPS_FACTORY
    _SEMANTIC_OPS_FACTORY = factory


class LabRuntime(LabRuntimeSemanticMixin, ABC):
    """Backend-neutral lab lifecycle, exec, and composed semantic observation APIs."""

    DEFAULT_CAPABILITIES = frozenset(
        {
            "exec",
            "inspect",
            "node_status",
            "interface",
            "ip",
            "route",
            "dns",
            "service",
            "tc",
            "nft",
            "iptables",
            "process",
            "pidfile",
            "file",
            "frr",
            "traffic",
            "k8s",
        }
    )

    _lab_api_cache: tuple[Callable[[LabRuntime], Any], Any] | None = None
    _semantic_ops_cache: (
        tuple[Callable[[LabRuntime], SemanticOpsProtocol], SemanticOpsProtocol] | None
    ) = None

    @property
    def backend(self) -> Backend | str:
        return type(self).__name__

    @property
    def capabilities(self) -> frozenset[str]:
        return self.DEFAULT_CAPABILITIES

    @property
    def lab_api(self) -> Any:
        """Backend-neutral lab operations API (host, tc, nft, frr, …)."""
        factory = _LAB_API_FACTORY
        if factory is None:
            raise NikaContractError(
                "Lab API factory is not registered; import nika.service.lab first."
            )
        cached = self._lab_api_cache
        if cached is not None and cached[0] is factory:
            return cached[1]
        api = factory(self)
        self._lab_api_cache = (factory, api)
        return api

    @property
    def semantic_ops(self) -> SemanticOpsProtocol:
        """Cached, statically typed semantic-operations adapter for this runtime."""
        factory = _SEMANTIC_OPS_FACTORY
        if factory is None:
            raise NikaContractError(
                "Runtime semantic-operations factory is not registered; "
                "import nika.service.lab first."
            )
        cached = self._semantic_ops_cache
        if cached is not None and cached[0] is factory:
            return cached[1]
        ops = factory(self)
        self._semantic_ops_cache = (factory, ops)
        return ops

    def has_capability(self, capability: str) -> bool:
        return capability in self.capabilities

    def require_capabilities(self, *capabilities: str) -> None:
        missing = [
            capability
            for capability in capabilities
            if not self.has_capability(capability)
        ]
        if not missing:
            return
        missing_text = ", ".join(missing)
        supported = ", ".join(sorted(self.capabilities)) or "none"
        raise RuntimeCapabilityError(
            f"Runtime backend {self.backend!r} for lab {self.lab_name!r} does not support "
            f"required capability/capabilities: {missing_text}. Supported capabilities: {supported}."
        )

    @property
    @abstractmethod
    def lab_name(self) -> str:
        """Logical lab name used by sessions and workflows."""

    @abstractmethod
    def deploy(self) -> bool:
        """Deploy the lab if it is not already running.

        Return True when this call deployed it, False when it already existed.
        """

    @abstractmethod
    def destroy(self) -> None:
        """Tear down the lab."""

    @abstractmethod
    def exists(self) -> bool:
        """Return True when the lab has at least one running node."""

    def has_leftover_resources(self) -> bool:
        """Return True when lab resources remain even though no node is running."""
        return False

    @abstractmethod
    def inspect(self) -> list[dict[str, Any]]:
        """Return container rows aligned with ``list_lab_containers`` shape."""

    @abstractmethod
    def list_nodes(self) -> list[str]:
        """Return logical node names in the lab."""

    @abstractmethod
    def exec(self, node: str, cmd: str, *, timeout: float = 10.0) -> str:
        """Run a command inside ``node`` and return stdout/stderr text."""

    @abstractmethod
    def get_container(self, node: str) -> Container:
        """Return the Docker container for logical ``node``."""

    @abstractmethod
    def pause(self, node: str) -> None:
        """Pause the container backing ``node``."""

    @abstractmethod
    def unpause(self, node: str) -> None:
        """Unpause the container backing ``node``."""

    def get_connected_devices(self, node: str) -> list[str]:
        """Return neighbor node names connected to ``node``; override when topology is available."""
        return []

    def drop_boot_sources(self) -> None:
        """Remove deploy-time copies of node files that stay readable inside nodes."""
        return
