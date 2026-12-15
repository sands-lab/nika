"""Session close removes owned bridge ports and flap workers without touching sibling sessions."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.runtime.shared.host_tc import HostTcController
from nika.utils.session_store import SessionStore
from nika.workflows.env.start import start_net_env
from nika.workflows.session.close import close_session
from tests.support.prerequisites import docker_available

pytestmark = pytest.mark.e2e


@pytest.mark.skipif(not docker_available(), reason="Docker required for Kathara")
def test_close_stops_flap_and_preserves_sibling_session(tmp_path) -> None:
    sessions = []
    token = uuid4().hex[:8]
    try:
        for tag in ("target", "sibling"):
            sid = start_net_env(
                "simple_bgp",
                None,
                instance_tag=f"bridge-{tag}-{token}",
                result_dir=str(tmp_path),
            )
            sessions.append(sid)
        target, sibling = [SessionStore().get_session(sid) for sid in sessions]
        env = get_net_env_instance("simple_bgp", lab_name=target["lab_name"])
        runtime = env._build_runtime()
        peer_env = get_net_env_instance("simple_bgp", lab_name=sibling["lab_name"])
        peer_runtime = peer_env._build_runtime()
        target_tc = HostTcController(runtime)
        sibling_tc = HostTcController(peer_runtime)
        # The sibling uses the Docker-only control path and owns its helper.
        sibling_tc._docker_only = True
        port = target_tc.peer_name("router1", "eth0")
        sibling_port = sibling_tc.peer_name("router1", "eth0")
        ends = target_tc.wire_ends(port)
        assert len(ends) == 2
        assert all(Path("/sys/class/net", dev).exists() for dev in ends)
        target_tc.start_link_flap(port, 1, 1)
        assert target_tc.link_flap_running(port)
        close_session(session_id=sessions[0])
        assert not runtime.has_leftover_resources()
        if not target_tc._docker_only:
            assert not target_tc.link_flap_running(port)
        assert all(not Path("/sys/class/net", dev).exists() for dev in ends)
        assert sibling_tc.peer_name("router1", "eth0") == sibling_port
        sibling_tc._helper.reload()
        assert sibling_tc._helper.status == "running"
        with pytest.raises(FileNotFoundError):
            SessionStore().get_session(sessions[0])

        assert "0% packet loss" in peer_runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )
        sibling_tc.start_link_flap(sibling_port, 60, 60)
        assert sibling_tc.link_peer_down(sibling_port)
        sibling_tc.stop_link_flap(sibling_port)
        assert not sibling_tc.link_flap_running(sibling_port)
        assert "0% packet loss" in peer_runtime.exec(
            "router1", "ping -c 2 -W 2 193.10.11.2"
        )
        close_session(session_id=sessions[1])
        assert not peer_runtime.has_leftover_resources()
    finally:
        errors = []
        for sid in sessions:
            try:
                close_session(session_id=sid)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("Session cleanup failed", errors)
