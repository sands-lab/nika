"""ISP scenario bindings and protocol variants for coverage reports."""

from nika.net_env.isp.identity import FIXED_PROFILES, FixedProfile, isp_scenario_id
from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec
from nika.topology.catalog import (
    SNDLIB_TOPOLOGY_NAMES,
    ZOO_TOPOLOGY_NAMES,
    isp_topology_size,
)


class FixedIspSpec(NetEnvSpec):
    """A named policy profile carries its own protocol stack and FRR config."""

    def benchmark_variants(self, failure_cls, native_profiles):
        from nika.net_env.isp.profiles import isp_stack_for_backend

        if "kathara" in self.supported_backends:
            yield isp_stack_for_backend("kathara")


class IspSpec(NetEnvSpec):
    """Base topologies select protocols per failure and size devices per graph."""

    def benchmark_platforms(self) -> tuple[str, ...]:
        from nika.net_env.isp.capacity import containerlab_isp_supported

        platforms = sorted(self.device_profiles or {})
        if containerlab_isp_supported(self.lab_name, "sonic"):
            platforms.append("sonic")
        return tuple(platforms)

    def _stacks(self, failure_cls, native_profiles):
        from nika.net_env.isp.capacity import containerlab_isp_supported
        from nika.net_env.isp.profiles import isp_stack_for_backend

        supported = getattr(failure_cls, "supported_backends", None)
        # Failures without declared backends default to Kathara. A Containerlab
        # platform may still implement the necessary fault operations.
        backends = (
            self.supported_backends
            if failure_cls is None
            else (("kathara",) if supported is None else supported)
        )
        stacks = []
        if "kathara" in self.supported_backends and "kathara" in backends:
            stacks.append(isp_stack_for_backend("kathara"))
            stacks.extend(
                {"backend": "kathara", "device_profile": profile}
                for profile in native_profiles
            )
        if "containerlab" in self.supported_backends:
            for stack in (
                isp_stack_for_backend("containerlab"),
                {"backend": "containerlab", "device_profile": "sonic"},
            ):
                profile = stack["device_profile"]
                if not containerlab_isp_supported(self.lab_name, profile):
                    continue
                if "containerlab" in backends or (
                    failure_cls is not None
                    and failure_cls.is_compatible(
                        self.lab_name, profile, backend="containerlab"
                    )
                ):
                    stacks.append(stack)
        if not stacks and "kathara" in self.supported_backends:
            stacks.append(isp_stack_for_backend("kathara"))
        return stacks

    def benchmark_variants(self, failure_cls, native_profiles):
        from nika.net_env.isp.inject_targets import isp_protocol_for

        if failure_cls is None:
            protocol = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False}
        else:
            protocol = isp_protocol_for(failure_cls, set(failure_cls.TAGS))
            if protocol["rpki"]:
                # RPKI deployments use the fixed policy profiles.
                return
        for stack in self._stacks(failure_cls, native_profiles):
            if failure_cls is None or failure_cls.is_compatible(
                self.lab_name, stack["device_profile"]
            ):
                yield {**protocol, **stack}


_ISP_SESSION_METADATA_PARAMS = ("topo_size", "topo")
_LINUX_PMTU_VARIANTS = ("isis", "ospf", "ibgp_rr")
# 11-router SR Linux labs use about 10 host cores natively.
_HIGH_CPU_TOPOLOGIES = frozenset({"pdh", "di-yuan", "dfn-gwin"})


def _special(spec: FixedProfile) -> NetEnvSpec:
    topo, profile = spec.topo, spec.profile
    name = spec.scenario_id
    return FixedIspSpec(
        catalog_order=90,
        lab_name=name,
        module=f"nika.net_env.isp.specials.{profile}",
        class_name=spec.class_name,
        family="isp",
        coverage_major=topo == "abilene",
        linux_pmtu=spec.linux_pmtu,
        session_metadata_params=_ISP_SESSION_METADATA_PARAMS,
        tags=(
            "isp",
            "sndlib",
            "frr",
            "ospf",
            "bgp",
            "ebgp",
            profile,
            "igp",
            "link",
            "icmp",
        ),
        supported_backends=("kathara",),
        topo_size=isp_topology_size(topo),
        deploy_defaults={"topo": topo, "scenario_id": name},
    )


SPECIALS = tuple(_special(profile) for profile in FIXED_PROFILES)

_ISP_BASE_TAGS: tuple[str, ...] = (
    "isp",
    "sndlib",
    "frr",
    "isis",
    "ospf",
    "bgp",
    "igp",
    "link",
    "icmp",
    "srl",
    "containerlab",
)

_ISP_NATIVE_BINDING = BackendEnvBinding(
    module="nika.net_env.isp.kathara.vendor", class_name="IspVendor"
)
_ISP_DEVICE_PROFILES: dict[str, BackendEnvBinding] = {
    "iosxr": _ISP_NATIVE_BINDING,
    "routeros": _ISP_NATIVE_BINDING,
}

_ISP_BACKEND_BINDINGS: dict[str, BackendEnvBinding] = {
    "kathara": BackendEnvBinding(
        module="nika.net_env.isp.kathara.lab",
        class_name="Isp",
    ),
    "containerlab": BackendEnvBinding(
        module="nika.net_env.isp.containerlab.lab",
        class_name="Isp",
    ),
}


_ISP_ZOO_TAGS: tuple[str, ...] = (
    "isp",
    "topology_zoo",
    "frr",
    "isis",
    "ospf",
    "bgp",
    "igp",
    "link",
    "icmp",
)

_COVERAGE_TOPOLOGIES = {"abilene", "france", "pioro40"}
_COVERAGE_TAGS = ("isp", "sndlib", "frr", "igp", "link", "icmp")
_VARIANTS = {
    "isis": (*_COVERAGE_TAGS, "isis"),
    "ospf": (*_COVERAGE_TAGS, "ospf"),
    "ibgp_rr": (*_COVERAGE_TAGS, "isis", "bgp"),
    "ebgp": (*_COVERAGE_TAGS, "ospf", "bgp", "ebgp"),
}


def _base(topo: str, *, zoo: bool) -> NetEnvSpec:
    name = isp_scenario_id(topo)
    major = topo in _COVERAGE_TOPOLOGIES
    return IspSpec(
        catalog_order=160,
        lab_name=name,
        module="nika.net_env.isp.kathara.lab",
        class_name="Isp",
        tags=_ISP_ZOO_TAGS if zoo else _ISP_BASE_TAGS,
        supported_backends=("kathara",) if zoo else ("kathara", "containerlab"),
        topo_size=isp_topology_size(topo),
        backend_bindings=None if zoo else _ISP_BACKEND_BINDINGS,
        device_profiles=_ISP_DEVICE_PROFILES,
        deploy_defaults={"topo": topo, "scenario_id": name},
        family="isp",
        coverage_major=major,
        linux_pmtu=_LINUX_PMTU_VARIANTS if topo == "abilene" else False,
        vm_cpus=12 if (not zoo and topo in _HIGH_CPU_TOPOLOGIES) else None,
        session_metadata_params=_ISP_SESSION_METADATA_PARAMS,
        coverage_variants=_VARIANTS if major else {},
        benchmark_excluded=zoo,
    )


SCENARIOS = (
    *SPECIALS,
    *(_base(topo, zoo=False) for topo in SNDLIB_TOPOLOGY_NAMES),
    *(_base(topo, zoo=True) for topo in ZOO_TOPOLOGY_NAMES),
)
