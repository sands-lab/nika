"""Read-only ISP inputs shared by routing contracts and the E2E matrix."""

from functools import cache
from pathlib import Path

from nika.config import BENCHMARK_DIR
from nika.net_env.isp.validation.experiments import (
    build_benchmark_isp_experiment,
    isp_profiles_from_rows,
)
from nika.release.load_config import load_benchmark_input


def benchmark_isp_profiles(manifests: list[Path]):
    """Load benchmark manifests and deduplicate their ISP deployment profiles."""
    return isp_profiles_from_rows(
        (manifest, load_benchmark_input(manifest)) for manifest in manifests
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
    from nika.failures import ensure_routing_failure_check_resolver_registered

    ensure_routing_failure_check_resolver_registered()
    return build_benchmark_isp_experiment(BENCHMARK_PROFILES[key])
