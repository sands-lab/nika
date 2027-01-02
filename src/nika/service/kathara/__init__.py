from nika.service.kathara.base_api import KatharaBaseAPI
from nika.service.kathara.bmv2_api import BMv2APIMixin, KatharaBMv2API
from nika.service.kathara.netflow_api import NetflowAPIMixin
from nika.service.kathara.prometheus_api import PrometheusAPIMixin
from nika.service.kathara.sdn_api import KatharaSdnAPI, SdnAPIMixin
from nika.service.kathara.syslog_api import SyslogAPIMixin
from nika.service.kathara.telemetry_api import KatharaTelemetryAPI, TelemetryAPIMixin
from nika.service.lab.frr_api import FRRAPIMixin
from nika.service.lab.intf_api import IntfAPIMixin
from nika.service.lab.iosxr_api import IOSXRAPIMixin
from nika.service.lab.k8s_api import K8sAPIMixin
from nika.service.lab.nft_api import NFTableMixin
from nika.service.lab.routeros_api import RouterOSAPIMixin
from nika.service.lab.tc_api import TCMixin


class KatharaFRRAPI(KatharaBaseAPI, FRRAPIMixin):
    pass


class KatharaIntfAPI(KatharaBaseAPI, IntfAPIMixin):
    pass


class KatharaIOSXRAPI(KatharaBaseAPI, IOSXRAPIMixin):
    pass


class KatharaNFTableAPI(KatharaBaseAPI, NFTableMixin):
    pass


class KatharaRouterOSAPI(KatharaBaseAPI, RouterOSAPIMixin):
    pass


class KatharaTCAPI(KatharaBaseAPI, TCMixin):
    pass


__all__ = [
    "KatharaAPIALL",
    "KatharaBaseAPI",
    "KatharaBMv2API",
    "KatharaFRRAPI",
    "KatharaIntfAPI",
    "KatharaIOSXRAPI",
    "KatharaNFTableAPI",
    "KatharaRouterOSAPI",
    "KatharaSdnAPI",
    "KatharaTCAPI",
    "KatharaTelemetryAPI",
]


class KatharaAPIALL(
    KatharaBaseAPI,
    BMv2APIMixin,
    FRRAPIMixin,
    IntfAPIMixin,
    IOSXRAPIMixin,
    NetflowAPIMixin,
    PrometheusAPIMixin,
    RouterOSAPIMixin,
    SyslogAPIMixin,
    NFTableMixin,
    TCMixin,
    TelemetryAPIMixin,
    K8sAPIMixin,
    SdnAPIMixin,
):
    """Combined API for all Kathara functionalities."""

    pass
