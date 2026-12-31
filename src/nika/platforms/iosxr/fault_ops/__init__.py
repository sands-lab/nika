"""IOS XR (XRd) provider for failure operations on native routers."""

from __future__ import annotations

from nika.platforms.iosxr.fault_ops.base import (
    _FILTER_ACL,
    IosxrFaultOpsBase,
    _replace_command,
)
from nika.platforms.iosxr.fault_ops.bgp import IosxrBgpMixin
from nika.platforms.iosxr.fault_ops.interfaces import (
    FRAG_FILTER_ACL,
    IosxrInterfacesMixin,
)
from nika.platforms.iosxr.fault_ops.isis import IosxrIsisMixin
from nika.platforms.iosxr.fault_ops.ospf import _OSPF_FILTER_ACL, IosxrOspfMixin

__all__ = [
    "FAULT_OPS",
    "FRAG_FILTER_ACL",
    "IosxrBgpMixin",
    "IosxrFaultOps",
    "IosxrFaultOpsBase",
    "IosxrInterfacesMixin",
    "IosxrIsisMixin",
    "IosxrOspfMixin",
    "_FILTER_ACL",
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


FAULT_OPS = IosxrFaultOps
