"""How a packet fabric presents its forwarding design to NetKAT and its live lab."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nika.validation.netkat.adapters import p4runtime_network


@dataclass(frozen=True)
class ForwardingFrontend:
    """Returned by ``NetworkEnvBase.forwarding_frontend``."""

    model: Any
    # Forwarding entries the fabric's controller installs for ``model``.
    build_candidate: Callable[[Any], dict[str, Any]]
    # (model, candidate) -> NetKAT network.
    network: Callable[[Any, dict[str, Any]], Any]
    # P4 source whose forwarding slice is compiled; None for OpenFlow rules.
    program: Path | None
    # (runtime, endpoint, mutated candidate, timeout) applies the mutation that
    # removes the endpoint's route and restores the route on exit.
    lose_route: Callable[..., AbstractContextManager[None]]


@contextmanager
def _withdraw_lpm_entry(runtime, endpoint, mutated, timeout) -> Iterator[None]:
    from nika.net_env.utils.kathara.p4_fabric import run_manager
    from nika.net_env.utils.kathara.p4runtime_writes import p4runtime_write

    result = p4runtime_write(
        runtime,
        endpoint.switch,
        [{"type": "DELETE", "lpm": {"prefix": f"{endpoint.address}/32"}}],
    )
    if not result.get("ok"):
        raise RuntimeError("Native LPM withdrawal failed")
    try:
        yield
    finally:
        if not run_manager(runtime, "apply", "--switch", endpoint.switch).get("ok"):
            raise RuntimeError("Native LPM restoration failed")


def p4_frontend(model, build_candidate, program: Path) -> ForwardingFrontend:
    """Frontend of a fabric programmed by the shared P4Runtime manager."""
    return ForwardingFrontend(
        model=model,
        build_candidate=build_candidate,
        network=p4runtime_network,
        program=program,
        lose_route=_withdraw_lpm_entry,
    )
