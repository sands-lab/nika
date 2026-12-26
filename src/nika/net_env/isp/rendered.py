"""Stored netlab configurations for ISP deployments.

Each ISP scenario stores one variant per IGP, BGP mode and device profile
that the benchmark uses, under ``isp/rendered/<scenario>/<variant>``. A
deployment without stored configurations, such as an ad-hoc topology or a
design netlab cannot generate, keeps NIKA's rendering.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from nika.config import BENCHMARK_DIR, BENCHMARK_POOL_DIR
from nika.net_env.routing.bgp import BgpPlan
from nika.net_env.routing.bgp.config import BgpMode
from nika.net_env.routing.igp import RoutingPlan
from nika.net_env.routing.igp.config import (
    DEFAULT_CONSTANT_METRIC,
    DEFAULT_METRIC_STRATEGY,
    MetricStrategy,
)
from nika.utils.yaml_io import load_yaml

# Deployment options that select a stored variant.
VARIANT_OPTIONS = ("igp", "bgp_mode", "rpki", "rtbh", "device_profile", "backend")
# Device profiles whose ISP deployments run the stored netlab configurations.
RENDERED_PROFILES = frozenset({"frr", "nokia_srlinux", "iosxr", "routeros"})


@lru_cache(maxsize=2)
def _release_cases(text: str) -> dict[str, list[dict]]:
    """Index dev and test by content so edited manifests take effect immediately."""
    cases = defaultdict(list)
    for case in load_yaml(text)["cases"]:
        cases[case["scenario"]].append(case)
    return dict(cases)


def benchmark_variants(scenario: str) -> list[dict]:
    """Deployment options of the scenario's cases in the pool and current release."""
    from nika.config import BENCHMARK_VERSION

    cases = []
    for path in sorted((BENCHMARK_POOL_DIR / scenario).glob("*.yaml")):
        data = load_yaml(path.read_text())
        for section in ("failure", "healthy"):
            cases += (data.get(section) or {}).get("cases", [])
        cases += (data.get("healthy") or {}).get("variants", [])
    release = BENCHMARK_DIR / "releases" / BENCHMARK_VERSION
    for split in ("dev", "test"):
        path = release / f"{split}.yaml"
        if path.exists():
            cases.extend(_release_cases(path.read_text()).get(scenario, ()))
    variants = []
    for case in cases:
        options = {k: case[k] for k in VARIANT_OPTIONS if k in case}
        if options.get("device_profile", "frr") not in RENDERED_PROFILES:
            continue
        if options not in variants:
            variants.append(options)
    return variants


class IspRendered:
    """Rendered-configuration hooks shared by the ISP environment classes."""

    plan: RoutingPlan
    bgp_plan: BgpPlan | None
    bgp_mode: BgpMode
    device_profile: str
    scenario_id: str
    metric_strategy: MetricStrategy
    constant_metric: int

    STORES_RENDERED_CONFIGS = True

    rendered_variants = staticmethod(benchmark_variants)

    def rendered_parts(self) -> tuple[str, ...]:
        parts = [self.plan.igp, self.bgp_mode, self.device_profile]
        parts += [name for name in ("rpki", "rtbh") if getattr(self, name, False)]
        if (self.metric_strategy, self.constant_metric) != (
            DEFAULT_METRIC_STRATEGY,
            DEFAULT_CONSTANT_METRIC,
        ):
            parts.append(f"{self.metric_strategy}{self.constant_metric}")
        return ("isp", "rendered", self.scenario_id, "-".join(parts))

    def _netlab_topology(self) -> dict | None:
        """The netlab input, or None when netlab cannot generate this deployment."""
        if "_netlab_input" not in self.__dict__:
            from nika.net_env.synthesis.netlab_plan import netlab_topology

            try:
                topology = netlab_topology(
                    self.plan, self.bgp_plan, self.device_profile
                )
            except ValueError:
                topology = None
            self._netlab_input = topology
        return self._netlab_input

    def netlab_renderable(self) -> bool:
        return (
            self.device_profile in RENDERED_PROFILES
            and self._netlab_topology() is not None
        )

    def netlab_render_input(self) -> dict:
        # The plans also feed the steps that complete netlab's output, such
        # as the RPKI/RTBH overlay and iBGP policy attachment.
        return {
            "topology": self._netlab_topology(),
            "plan": asdict(self.plan),
            "bgp": asdict(self.bgp_plan) if self.bgp_plan else None,
        }

    def render_netlab_configs(self, directory: Path) -> dict[str, str]:
        from nika.net_env.synthesis.netlab_plan import generate_plan_configs

        return generate_plan_configs(self, directory)
