"""IOS XR (XRd) provider for failure operations on native routers."""

from __future__ import annotations

from nika.net_env.utils.iosxr.fault_ops.base import (
    _FILTER_ACL,
    IosxrFaultOpsBase,
    _replace_command,
)
from nika.net_env.utils.iosxr.fault_ops.bgp import IosxrBgpMixin
from nika.net_env.utils.iosxr.fault_ops.interfaces import (
    FRAG_FILTER_ACL,
    IosxrInterfacesMixin,
)
from nika.net_env.utils.iosxr.fault_ops.isis import IosxrIsisMixin
from nika.net_env.utils.iosxr.fault_ops.ospf import _OSPF_FILTER_ACL, IosxrOspfMixin

__all__ = [
    "IosxrBgpMixin",
    "IosxrFaultOps",
    "IosxrFaultOpsBase",
    "IosxrInterfacesMixin",
    "IosxrIsisMixin",
    "IosxrOspfMixin",
    "_FILTER_ACL",
    "FRAG_FILTER_ACL",
    "_OSPF_FILTER_ACL",
    "_replace_command",
]


class IosxrFaultOps(
    IosxrBgpMixin,
    IosxrOspfMixin,
    IosxrIsisMixin,
    IosxrInterfacesMixin,
):
    """Composite IOS XR (XRd) failure-operations provider."""
