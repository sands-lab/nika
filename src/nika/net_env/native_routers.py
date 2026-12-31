"""Per-node native router profiles for Kathara Ethernet environments.

An environment groups its routers into roles and declares which roles may run
each native profile. Selecting a profile with ``device_profile`` converts only
the routers in those roles; bridging gateways, tunnel edges, hosts and services
keep their FRR/Linux design, so topology, tasks and ground truth are unchanged.
Without a native profile the environment is built exactly as before.
"""

from __future__ import annotations

from nika.net_env.contract import ValidationReport
from nika.net_env.native_types import (
    NativeConversion as NativeConversion,
)
from nika.net_env.native_types import (
    NativeInterface as NativeInterface,
)
from nika.net_env.native_types import (
    NativeRouterNode as NativeRouterNode,
)
from nika.net_env.native_types import (
    NativeRouterPlan as NativeRouterPlan,
)
from nika.net_env.native_types import (
    NativeRouterPlatform as NativeRouterPlatform,
)
from nika.net_env.native_types import (
    NativeRouterValidation as NativeRouterValidation,
)
from nika.net_env.native_types import (
    router_sketches as router_sketches,
)
from nika.platforms.registry import get_platform
from nika.platforms.spec import DeviceProfile


def platform_rate_limit_kbps(profile: str | None) -> int | None:
    """Per-interface send cap of native ``profile``'s routers, or ``None``."""
    platform = get_platform(profile)
    return platform.interface_rate_kbps if platform is not None else None


def native_platform(profile: str) -> NativeRouterPlatform:
    if profile == DeviceProfile.IOSXR:
        from nika.net_env.utils.iosxr.platform import PLATFORM

        return PLATFORM
    if profile == DeviceProfile.ROUTEROS:
        from nika.net_env.utils.routeros.platform import PLATFORM

        return PLATFORM
    raise ValueError(f"No native router platform for device_profile={profile!r}")


def native_validation(profile: str) -> NativeRouterValidation:
    validation = native_platform(profile).validation
    if validation is None:
        raise ValueError(f"Native platform {profile} has no validation projection")
    return validation


def design_analyzed_routers(env) -> dict[str, str]:
    """Return native routers analyzed through their FRR design, with profiles."""
    return {
        name: profile
        for name, profile in getattr(env, "native_routers", {}).items()
        if (validation := native_platform(profile).validation) is not None
        and validation.batfish_config is None
    }


def require_native_validation(env) -> None:
    """Reject native routers whose platform has no validation projection."""
    for name, profile in getattr(env, "native_routers", {}).items():
        if native_platform(profile).validation is None:
            raise ValueError(
                f"No mixed-vendor validation projection for {profile} router {name}"
            )


def native_router_plan(env) -> NativeRouterPlan:
    """Describe the environment's native routers from their concrete configs."""
    nodes = []
    for name, profile in sorted(env.native_routers.items()):
        validation = native_validation(profile)
        nodes.append(validation.node(name, env.deployment_configs[name]))
    return NativeRouterPlan(tuple(nodes))


def verify_native_router_contract(env, fallback):
    """Return a runtime verifier that observes each intent on its own platform.

    Intents observed on a native router (the adjacency's local node, the
    route's node or the probe source) use that vendor's verifier; all others
    use ``fallback``, the environment's FRR/Linux verifier. Results keep the
    contract's order, so reports compare across vendors.
    """
    routers = native_router_plan(env)

    def observer(intent):
        for candidate in (intent.adjacency, intent.route_next_hops, intent.bgp_route):
            if candidate is not None:
                return getattr(candidate, "local_node", None) or candidate.node
        return intent.source.name if intent.source is not None else None

    def verify(runtime, *, contract, plan=None):
        groups = {}
        for intent in contract.intents:
            profile = env.native_routers.get(observer(intent))
            groups.setdefault(profile, []).append(intent)
        rows = {}
        for profile, intents in groups.items():
            part = contract.model_copy(update={"intents": tuple(intents)})
            if profile is None:
                report = fallback(runtime, contract=part, plan=None)
            else:
                report = native_validation(profile).verify_contract(
                    runtime, part, routers
                )
            rows.update({row.intent: row for row in report.results})
        name = "+".join(sorted(p or "frr" for p in groups)) + "-runtime"
        # Each row keeps the platform verifier that observed it as evidence.
        return ValidationReport.from_results(
            contract,
            name,
            [
                rows[intent.id].model_copy(
                    update={
                        "verifier": name,
                        "evidence": {
                            **rows[intent.id].evidence,
                            "platform_verifier": rows[intent.id].verifier,
                        },
                    }
                )
                for intent in contract.intents
            ],
        )

    return verify
