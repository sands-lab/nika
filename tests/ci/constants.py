"""Shared CI smoke scenario and image lists.

Curated cases use published net-env pool scenarios and the same inject/verify
workflows a user would run locally (``nika env run`` / failure inject /
``evaluate_scenario``). Test-only fixtures such as ``simple_bgp`` are excluded.
"""

from __future__ import annotations

from nika.net_env.utils.kathara.docker_files.docker_images import (
    NIKA_IMAGE_DOCKERFILES,
)
from tests.ci.plan import STARTUP_SCENARIOS

# Locally buildable nika/* images exercised by the image matrix.
CI_NIKA_IMAGES: tuple[str, ...] = tuple(NIKA_IMAGE_DOCKERFILES.keys())

# Light startup scenarios (topo_size=s). dc_clos and min3clos start in the
# mock-agent pipeline jobs instead. The CI planner owns the list.
CI_KATHARA_STARTUP_SCENARIOS: tuple[str, ...] = STARTUP_SCENARIOS
