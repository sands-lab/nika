"""Enumerate scenario deployments without starting a network environment."""

from __future__ import annotations

from dataclasses import dataclass

from nika.net_env.scenario import NetEnvSpec


@dataclass(frozen=True)
class DeploymentVariant:
    """Deployment arguments. Fixed topologies omit the size selector."""

    lab_name: str
    topo_size: str | None
    backend: str
    device_profile: str | None


def enumerate_deployments(spec: NetEnvSpec) -> tuple[DeploymentVariant, ...]:
    """Expand benchmark-eligible sizes and backend profiles in declaration order.

    Native size limits live on the registered lab classes. Load them only
    when enumerating a scalable environment with native profiles.
    """
    sizes = spec.topo_size if isinstance(spec.topo_size, list) else (None,)
    native = spec.device_profiles or {}
    limits: dict[str, tuple[str, ...] | None] = {}
    if native and isinstance(spec.topo_size, list):
        from nika.net_env.net_env_pool import (
            list_all_net_envs,
            scenario_device_profile_sizes,
        )

        registered = list_all_net_envs().get(spec.lab_name)
        if registered and registered.device_profiles == spec.device_profiles:
            limits = {
                profile: scenario_device_profile_sizes(spec.lab_name, profile)
                for profile in native
            }

    variants: list[DeploymentVariant] = []
    for backend in spec.supported_backends:
        # The binding may override the default class without adding a backend.
        spec.binding_for(backend)
        profiles: tuple[str | None, ...] = (None,)
        if backend == "kathara":
            profiles = (None, *native)
        elif backend == "containerlab":
            profiles = spec.containerlab_device_profiles
            if not profiles:
                # A topology may exclude even the implicit default by capacity.
                # Only additional platforms need an explicit selector.
                additional = spec.benchmark_platforms()
                eligible = []
                for variant in spec.benchmark_variants(None, []):
                    options = variant or {}
                    if options.get("backend", spec.supported_backends[0]) == backend:
                        profile = options.get("device_profile")
                        eligible.append(profile if profile in additional else None)
                profiles = tuple(eligible)
        for size in sizes:
            for profile in profiles:
                if (
                    backend == "kathara"
                    and profile
                    and (allowed := limits.get(profile))
                    and size not in allowed
                ):
                    continue
                variants.append(
                    DeploymentVariant(spec.lab_name, size, backend, profile)
                )
    return tuple(dict.fromkeys(variants))
