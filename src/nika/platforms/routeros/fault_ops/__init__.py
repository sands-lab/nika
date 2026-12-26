"""MikroTik RouterOS provider for failure operations on native routers.

Each operation applies a failure's root cause with RouterOS commands through
the internal management hop. RouterOS does not filter firewall rows by
interface or address in ``find``/``where`` unless values are quoted, so the
provider quotes typed values or selects rows after reading them.
"""

from __future__ import annotations

from nika.platforms.routeros.common import CLI_COMMAND
from nika.platforms.routeros.fault_ops.base import RouterOsFaultOpsBase
from nika.platforms.routeros.fault_ops.bgp import RouterOsBgpMixin
from nika.platforms.routeros.fault_ops.interfaces import RouterOsInterfacesMixin
from nika.platforms.routeros.fault_ops.isis_nat import RouterOsIsisNatMixin
from nika.platforms.routeros.fault_ops.ospf import RouterOsOspfMixin

__all__ = [
    "CLI_COMMAND",
    "FAULT_OPS",
    "RouterOsBgpMixin",
    "RouterOsFaultOps",
    "RouterOsFaultOpsBase",
    "RouterOsInterfacesMixin",
    "RouterOsIsisNatMixin",
    "RouterOsOspfMixin",
]


class RouterOsFaultOps(
    RouterOsBgpMixin,
    RouterOsOspfMixin,
    RouterOsInterfacesMixin,
    RouterOsIsisNatMixin,
):
    """Composite RouterOS failure-operations provider."""


FAULT_OPS = RouterOsFaultOps
