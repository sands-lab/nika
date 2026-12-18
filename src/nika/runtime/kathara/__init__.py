"""Kathara backend runtime."""

from nika.runtime.kathara.runtime import KatharaRuntime

NETWORK_PLUGINS = ("kathara/katharanp", "kathara/katharanp_p2p")

__all__ = ["KatharaRuntime", "NETWORK_PLUGINS"]
