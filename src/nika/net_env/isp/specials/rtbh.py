"""Fixed eBGP labs with an RTBH community policy."""

from nika.net_env.isp.specials import FixedEbgp


class IspAbileneEbgpRtbh(FixedEbgp):
    """Abilene eBGP lab with an RTBH community blackhole profile."""

    LAB_NAME = "isp_abilene_ebgp_rtbh"
    DESCRIPTION_NAME = "Abilene"


class IspDfnBwinEbgpRtbh(FixedEbgp):
    """DFN-BWIN eBGP lab with an RTBH community blackhole profile."""

    LAB_NAME = "isp_dfn-bwin_ebgp_rtbh"
    DESCRIPTION_NAME = "DFN-BWIN"
