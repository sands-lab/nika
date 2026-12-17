"""Backend-neutral routing plan compilation (SNDlib IR → topology + IGP)."""

from nika.net_env.routing.igp.config import (
    DEFAULT_CONSTANT_METRIC,
    DEFAULT_IGP,
    DEFAULT_METRIC_STRATEGY,
    DEFAULT_TOPO,
    SUPPORTED_IGPS,
    SUPPORTED_METRIC_STRATEGIES,
    IgpConfig,
)
from nika.net_env.routing.igp.errors import (
    IgpConfigError,
    PlanCompileError,
    RoutingPlanError,
)
from nika.net_env.routing.igp.models import (
    PlannedInterface,
    PlannedLink,
    PlannedNode,
    RoutingPlan,
)
from nika.net_env.routing.igp.plan import (
    active_igp_links,
    compile_routing_plan,
    igp_components,
    link_metric,
    slugify,
)

__all__ = [
    "DEFAULT_CONSTANT_METRIC",
    "DEFAULT_IGP",
    "DEFAULT_METRIC_STRATEGY",
    "DEFAULT_TOPO",
    "SUPPORTED_IGPS",
    "SUPPORTED_METRIC_STRATEGIES",
    "IgpConfig",
    "PlannedInterface",
    "PlannedLink",
    "PlannedNode",
    "PlanCompileError",
    "IgpConfigError",
    "RoutingPlanError",
    "RoutingPlan",
    "active_igp_links",
    "compile_routing_plan",
    "igp_components",
    "link_metric",
    "slugify",
]
