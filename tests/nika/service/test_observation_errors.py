"""Failed observations must not become healthy empty tool results."""

from unittest.mock import Mock

import pytest

from nika.service.kathara.sdn_api import SdnAPIMixin
from nika.service.lab.frr_api import FRRAPIMixin

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "api_type,method,kwargs",
    [
        (FRRAPIMixin, "frr_get_rpki_status", {"device": "router"}),
        (FRRAPIMixin, "frr_get_routing_state", {"device": "router"}),
        (SdnAPIMixin, "sdn_controller_logs", {}),
    ],
)
@pytest.mark.parametrize(
    "raw", ["command failed\n__rc=1", "Error executing command on node: unavailable"]
)
def test_tool_reports_failed_observation(api_type, method, kwargs, raw) -> None:
    api = api_type()
    api.exec_cmd = Mock(return_value=raw)
    with pytest.raises(RuntimeError, match="Observation"):
        getattr(api, method)(**kwargs)


def test_empty_controller_logs_remain_healthy() -> None:
    api = SdnAPIMixin()
    api.exec_cmd = Mock(return_value="__rc=0")
    assert api.sdn_controller_logs() == {"host": "onos", "rows": 80, "log": ""}
