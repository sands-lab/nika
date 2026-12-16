"""Named ISP labs pin the topology and policy even when given generic options."""

from nika.net_env.isp.identity import isp_topo_from_scenario
from nika.net_env.isp.kathara.lab import Isp


class FixedEbgp(Isp):
    DESCRIPTION_NAME: str
    RPKI = False

    def __init__(self, **kwargs) -> None:
        for key in ("size", "topo_size"):
            kwargs.pop(key, None)
        kwargs.update(
            topo=isp_topo_from_scenario(self.LAB_NAME),
            igp="ospf",
            bgp_mode="ebgp",
            rtbh=not self.RPKI,
            rpki=self.RPKI,
            scenario_id=self.LAB_NAME,
        )
        super().__init__(**kwargs)
        self.name = self.LAB_NAME
        policy = "an RTBH community policy (FRR)."
        if self.RPKI:
            from nika.net_env.isp.bgp.rpki_profile import rpki_design_note

            policy = "offline RPKI/ROV (FRR)." + rpki_design_note(self.inventory["bgp"])
        self.desc = (
            f"{self.DESCRIPTION_NAME} ISP topology with OSPF inside each AS, "
            f"eBGP between three AS regions, and {policy}{self.design_note}"
        )
