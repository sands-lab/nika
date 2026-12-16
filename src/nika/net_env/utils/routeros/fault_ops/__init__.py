"""MikroTik RouterOS provider for failure operations on native routers.

Each operation applies a failure's root cause with RouterOS commands through
the internal management hop. RouterOS does not filter firewall rows by
interface or address in ``find``/``where`` unless values are quoted, so the
provider quotes typed values or selects rows after reading them.
"""

from __future__ import annotations

from nika.net_env.utils.routeros.fault_ops.base import RouterOsFaultOpsBase
from nika.net_env.utils.routeros.fault_ops.bgp import RouterOsBgpMixin
from nika.net_env.utils.routeros.fault_ops.interfaces import RouterOsInterfacesMixin
from nika.net_env.utils.routeros.fault_ops.isis_nat import RouterOsIsisNatMixin
from nika.net_env.utils.routeros.fault_ops.ospf import RouterOsOspfMixin
from nika.service.lab.routeros_api import CLI_COMMAND

__all__ = [
    "CLI_COMMAND",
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
