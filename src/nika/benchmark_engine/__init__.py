"""Benchmark engine of release 0.1.0: the half of a release that stays pinned.

The current NIKA frontend starts this engine in a container and drives its
trials through the lifecycle operations of engine API version 1 (contract B).
See ``docs/development/benchmark-contracts.md``.
"""

import os

# Set while this NIKA serves its engine to a frontend (``nika engine serve``).
ENV_ENGINE_SERVER = "NIKA_ENGINE_SERVER"


def is_engine_server() -> bool:
    """True inside a benchmark engine container's service."""
    return os.environ.get(ENV_ENGINE_SERVER) == "1"
