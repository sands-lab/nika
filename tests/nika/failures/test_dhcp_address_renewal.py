"""A host address fault persists through real DHCP renewal and recovers cleanly."""

from __future__ import annotations

import subprocess
import time

import pytest

from nika.execution.env_start import start_net_env
from nika.execution.fault_inject import prepare_failure
from nika.execution.session_close import close_session
from nika.mcp.session_context import SESSION_ID_ENV
from nika.runtime.factory import runtime_for_session
from nika.utils.session import Session
from nika.utils.session_id import resolve_session_tag

pytestmark = pytest.mark.integration


_HOST = "pc_1_1_1_1"
_HOOK = "/etc/dhcp/dhclient-enter-hooks.d/address"


def _hold_through_renewals(session, name: str, inject: dict[str, str]) -> None:
    failure = prepare_failure(session, [name], {"host_name": _HOST, **inject})
    runtime = failure.failure.runtime
    original = runtime.get_host_ip(_HOST, "eth0", with_prefix=True)
    try:
        failure.inject()
        # The client keeps running. Injection leaves a static address, which
        # the next normal renewal turns into a dynamic one with a lifetime.
        deadline = time.monotonic() + 90
        while "dynamic" not in runtime.exec(
            _HOST, "ip -4 -o addr show dev eth0 scope global"
        ):
            assert failure.verify()["verified"], name
            assert time.monotonic() < deadline, "No natural DHCP renewal observed"
            time.sleep(2)
        assert failure.verify()["verified"], name
        runtime.renew_dhcp_leases([_HOST])
        assert failure.verify()["verified"], name
    finally:
        recovered = failure.recover()
    assert recovered["verified"], name
    assert runtime.exec(_HOST, f"cat {_HOOK}").strip() == "# Existing address policy"
    runtime.renew_dhcp_leases([_HOST])
    assert runtime.get_host_ip(_HOST, "eth0", with_prefix=True) == original
    assert "default via 10.1.1.1" in runtime.exec(_HOST, "ip -4 route show default")
    assert "0% packet loss" in runtime.exec(_HOST, "ping -c 2 -W 2 10.200.0.3")


@pytest.mark.usefixtures("docker_daemon")
def test_address_faults_survive_dhcp_renewal_and_recover(monkeypatch):
    session_id = start_net_env(
        "campus_lan", "s", session_tag=resolve_session_tag(context="test")
    )
    monkeypatch.setenv(SESSION_ID_ENV, session_id)
    try:
        session = Session().load_running_session(session_id=session_id)
        runtime_for_session(session).write_file(
            _HOST, _HOOK, "# Existing address policy\n"
        )
        for name, inject in (
            ("host_incorrect_ip", {"incorrect_ip": "192.0.2.77/24"}),
            ("host_incorrect_gateway", {}),
            ("host_incorrect_netmask", {"netmask_prefix": "8"}),
        ):
            _hold_through_renewals(session, name, inject)
    finally:
        close_session(session_id=session_id)


@pytest.mark.usefixtures("docker_daemon")
def test_missing_subnet_removes_stale_lease_backup_and_recovers(monkeypatch, tmp_path):
    session_id = start_net_env(
        "campus_lan", "s", session_tag=resolve_session_tag(context="test")
    )
    monkeypatch.setenv(SESSION_ID_ENV, session_id)
    runtime = None
    failure = None
    try:
        session = Session().load_running_session(session_id=session_id)
        runtime = runtime_for_session(session)
        host = "pc_1_1_1_1"
        original = runtime.get_host_ip(host, "eth0", with_prefix=True)
        assert original.startswith("10.1.1.")
        # dhcpd keeps the previous lease database when rewriting it. Reproduce
        # that normal precondition with the real, populated healthy database.
        runtime.exec(
            "dhcp_server",
            "cp /var/lib/dhcp/dhcpd.leases /var/lib/dhcp/dhcpd.leases~",
        )
        before = runtime.exec("dhcp_server", "cat /var/lib/dhcp/dhcpd.leases~")
        assert original.split("/")[0] in before
        failure = prepare_failure(
            session,
            ["dhcp_missing_subnet"],
            {"host_name": "dhcp_server", "host_name_2": host, "subnet": "10.1.1.0"},
        )
        failure.inject()
        assert failure.verify()["verified"]
        inspection = subprocess.run(
            [
                "uv",
                "run",
                "nika",
                "exec",
                "--session_id",
                session_id,
                "dhcp_server",
                "cat /etc/dhcp/dhcpd.conf; "
                "test ! -e /var/lib/dhcp/dhcpd.leases~ && echo NO_STALE_BACKUP",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
        (tmp_path / "dhcp-fault-inspection.txt").write_text(inspection)
        assert "NO_STALE_BACKUP" in inspection
        assert "subnet 10.1.1.0 netmask" not in inspection
        assert failure.recover()["verified"]
        failure = None
        assert runtime.get_host_ip(host, "eth0", with_prefix=True) == original
        assert "0% packet loss" in runtime.exec(host, "ping -c 2 -W 2 10.200.0.3")
    finally:
        try:
            if failure is not None:
                failure.recover()
        finally:
            close_session(session_id=session_id)
            if runtime is not None:
                assert not runtime.exists()
                assert not runtime.has_leftover_resources()
