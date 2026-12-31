"""Benchmark engine: the half of a benchmark release that stays pinned (contract B)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from nika.engine_protocol import LifecycleProtocol
from nika.utils.errors import NikaEngineError
from nika.utils.logger import ENV_ENGINE_SERVER, is_engine_server

_active: ContextVar[LifecycleProtocol | None] = ContextVar(
    "benchmark_engine", default=None
)


@cache
def _in_process() -> LifecycleProtocol:
    from nika.benchmark_engine.engine import BenchmarkEngine

    return BenchmarkEngine()


def benchmark_engine() -> LifecycleProtocol:
    """Return the lifecycle protocol that runs trials.

    That is the run's benchmark engine container when its release pins one,
    and otherwise the current NIKA's engine, called in process.
    """
    engine = _active.get()
    return engine if engine is not None else _in_process()


def engine_checks_fault_presence(
    engine: LifecycleProtocol, release: str | None = None
) -> bool:
    """True when *engine* logs its trials' fault-presence reads itself.

    The in-process engine always does. The frontend reads the fault through
    ``fault_check`` for an engine container whose ``describe`` omits it.
    """
    from nika.benchmark_engine.client import EngineClient

    if not isinstance(engine, EngineClient):
        return True
    return engine.describe(release).presence_checks


@contextmanager
def use_engine(engine: LifecycleProtocol) -> Iterator[LifecycleProtocol]:
    """Make *engine* the one ``benchmark_engine`` returns, for one run."""
    token = _active.set(engine)
    try:
        yield engine
    finally:
        _active.reset(token)


class EngineUnsupported(NikaEngineError, RuntimeError):
    """This run's execution settings cannot use a benchmark engine container."""


__all__ = [
    "ENV_ENGINE_SERVER",
    "EngineUnsupported",
    "benchmark_engine",
    "engine_checks_fault_presence",
    "is_engine_server",
    "use_engine",
]
