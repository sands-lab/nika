from __future__ import annotations

from nika.config import BENCHMARK_DIR
from nika.release.load_config import load_candidate_catalog


def inject_params_from_benchmark_yaml(
    scenario: str,
    failure: str,
    topo_size: str = "",
) -> dict[str, str]:
    """Load inject parameters for a benchmark row from the working pool."""
    pool = BENCHMARK_DIR / "working" / "pool"
    if pool.is_dir():
        for row in load_candidate_catalog(pool, env=scenario, failure=failure):
            if (
                row["scenario"] == scenario
                and row["failure"] == failure
                and (row.get("topo_size") or "") == (topo_size or "")
            ):
                return dict(row["inject"])
    raise ValueError(
        f"No benchmark inject entry for scenario={scenario!r}, failure={failure!r}, "
        f"topo_size={topo_size!r}; pass explicit inject parameters."
    )
