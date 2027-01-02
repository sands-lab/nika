from __future__ import annotations

import pytest

from tests.agent.sandbox_support import run_security_probe_with_gateway

pytestmark = [pytest.mark.integration, pytest.mark.sandbox]


@pytest.mark.usefixtures("require_sbx")
class SandboxSecurityIntegrationTest:
    def test_security_probe_with_gateway(self) -> None:
        run_security_probe_with_gateway()
