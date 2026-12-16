"""Fixed eBGP labs with offline RPKI/ROV."""

from nika.net_env.isp.specials import FixedEbgp


class _Rpki(FixedEbgp):
    RPKI = True
    DEFAULT_HOST_IMAGES = FixedEbgp.RPKI_HOST_IMAGES


class IspAbileneEbgpRpki(_Rpki):
    LAB_NAME = "isp_abilene_ebgp_rpki"
    DESCRIPTION_NAME = "Abilene"


class IspGeantEbgpRpki(_Rpki):
    LAB_NAME = "isp_geant_ebgp_rpki"
    DESCRIPTION_NAME = "GEANT"
