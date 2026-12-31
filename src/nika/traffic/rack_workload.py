"""Shared fanout/incast workload process builders."""

from __future__ import annotations

import zlib

from nika.traffic.workload import WorkloadProcess

FANOUT_PORT = 11311


def seed_for(node: str) -> str:
    return str(zlib.crc32(node.encode()) & 0xFFFF)


def fanout_processes(
    aggregator: str,
    workers: dict[str, str],
    *,
    count: int,
    size: int,
    period: str,
    port: int = FANOUT_PORT,
    worker_command: str = "shard",
    aggregator_command: str = "query-frontend",
    seed: str | None = None,
) -> list[WorkloadProcess]:
    """A query front end on ``aggregator`` and one shard per ``workers`` node.

    ``workers`` maps node name to IPv4 address.
    """
    processes = [
        WorkloadProcess(
            node=node,
            app="fanout",
            command=worker_command,
            traffic_source=False,
            args=("worker", "--port", str(port)),
        )
        for node in workers
    ]
    targets: list[str] = []
    for ip in workers.values():
        targets += ["--worker", f"{ip}:{port}"]
    processes.append(
        WorkloadProcess(
            node=aggregator,
            app="fanout",
            command=aggregator_command,
            args=(
                "aggregator",
                *targets,
                "--port",
                str(port),
                "--count",
                str(count),
                "--size",
                str(size),
                "--period",
                period,
                "--seed",
                seed or seed_for(aggregator),
            ),
        )
    )
    return processes
