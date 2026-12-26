"""Public scenario declarations, lab base class and readiness checks."""

from pkgutil import extend_path

from nika.net_env.base import NetworkEnvBase, ProbePath
from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.net_env.verify import build_lab_verify_result
from nika.runtime.spec import NodeRole

# Include scenario packages under every registered nika search root.
__path__ = extend_path(__path__, __name__)

__all__ = [
    "BackendEnvBinding",
    "NetEnvSpec",
    "NetworkEnvBase",
    "NodeRole",
    "ProbePath",
    "build_lab_verify_result",
    "nika_image",
]
