"""Read-only ISP inputs shared by routing contracts and the E2E matrix."""

from functools import cache

from nika.config import BENCHMARK_DIR
from nika.workflows.validation.benchmark_routing import (
    benchmark_isp_profiles,
    build_benchmark_isp_experiment,
)

# Collection needs the keys. Copy a profile before modifying its controls.
BENCHMARK_PROFILES = benchmark_isp_profiles(
    [
        BENCHMARK_DIR / "working/cases.yaml",
        BENCHMARK_DIR / "releases/0.2.0/dev.yaml",
        BENCHMARK_DIR / "releases/0.2.0/test.yaml",
    ]
)


@cache
def benchmark_design(key: str):
    """Only the original, frozen design is shared. Each deployment gets a new lab."""
    return build_benchmark_isp_experiment(BENCHMARK_PROFILES[key])
