"""Manual case launch through the CLI, real fault symptoms, and recovery."""

import json
import re
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from nika.cli.main import app
from nika.config import BENCHMARK_DIR
from nika.execution.presence import bound_injected_failure
from nika.execution.session_close import close_session
from nika.release.candidate_context import row_to_case
from nika.task_identity import task_id_for_row
from nika.utils.session import Session
from nika.utils.session_store import SessionStore
from nika.workflows.case import load_example_cases
from tests.support.prerequisites import docker_image_available

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.usefixtures("docker_daemon"),
]


@pytest.mark.parametrize(
    "scenario,host", [("dc_clos", "client_1_1"), ("iosxr_simple_bgp", "pc1")]
)
def test_manual_case_launch_and_recovery(
    tmp_path: Path, scenario: str, host: str
) -> None:
    import docker

    if scenario == "iosxr_simple_bgp":
        from nika.net_env.utils.iosxr.common import IMAGE

        if not docker_image_available(IMAGE):
            pytest.skip("Licensed XRd image required")
    catalog = (
        BENCHMARK_DIR / "working" / "pool" / scenario / "link_down.yaml"
        if scenario == "dc_clos"
        else None
    )
    row = next(
        row
        for row in load_example_cases(catalog, env=scenario, failure="link_down")
        if row["topo_size"] in ("s", "")
        and not row.get("device_profile")
        and row["inject"]["host_name"] == host
        and row["inject"]["intf_name"] == "eth0"
    )
    runner = CliRunner()
    session_id = None
    lab_name = None
    try:
        launched = runner.invoke(
            app,
            [
                "case",
                "run",
                task_id_for_row(row),
                *(["--catalog", str(catalog)] if catalog else []),
                "--result-dir",
                str(tmp_path),
            ],
        )
        match = re.search(r"^session_id=(\S+)$", launched.output, re.MULTILINE)
        if match:
            session_id = match.group(1)
        assert launched.exit_code == 0, launched.output
        assert session_id is not None, launched.output
        assert f"nika agent run --session_id {session_id}" in launched.output
        session = Session()
        session.load_running_session(session_id=session_id)
        lab_name = session.lab_name
        bound = bound_injected_failure(session_id)
        assert bound is not None
        failure, params = bound
        assert failure.verify_fault(params=params)["verified"]
        down = runner.invoke(
            app,
            [
                "exec",
                "--session_id",
                session_id,
                host,
                "cat /sys/class/net/eth0/operstate",
            ],
        )
        assert down.exit_code == 0, down.output
        assert down.output.strip() == "down"
        endpoints = row["root_causes"][0]["resource"]["name"].split("--")
        peer = next(
            endpoint for endpoint in endpoints if not endpoint.startswith(f"{host}:")
        )
        peer_host, peer_intf = peer.split(":", 1)
        if scenario == "iosxr_simple_bgp":
            from nika.net_env.iosxr_simple_bgp.lab import ROUTERS

            destination = str(ROUTERS[peer_host]["pc_ip"].ip)
        else:
            destination = failure.runtime.get_host_ip(peer_host, peer_intf)
        assert destination
        ping_args = [
            "exec",
            "--session_id",
            session_id,
            host,
            f"ping -c 1 -W 1 {destination}",
        ]
        failed_ping = runner.invoke(app, ping_args)
        assert (
            "100% packet loss" in failed_ping.output
            or "Network is unreachable" in failed_ping.output
        )
        assert failure.recover_fault(params=params)["verified"]
        restored = runner.invoke(app, ping_args)
        assert restored.exit_code == 0, restored.output
        assert (
            "0% packet loss" in restored.output
            and "100% packet loss" not in restored.output
        )
    finally:
        if session_id:
            close_session(session_id=session_id)
    assert session_id not in {
        item["session_id"] for item in SessionStore().list_running_sessions()
    }
    with closing(docker.from_env()) as client:
        assert not any(
            lab_name in container.name for container in client.containers.list(all=True)
        )


def test_failed_case_injection_cleans_up_its_lab(tmp_path: Path) -> None:
    import docker

    source = BENCHMARK_DIR / "working" / "pool" / "dc_clos" / "host_missing_ip.yaml"
    row = row_to_case(load_example_cases(source)[0])
    row["root_causes"] = [
        {
            "resource": {"kind": "interface", "node": "client_0", "name": "eth1"},
            "fault_type": "host_missing_ip",
        }
    ]
    catalog = tmp_path / "case.yaml"
    catalog.write_text(yaml.safe_dump({"cases": [row]}), encoding="utf-8")
    results = tmp_path / "results"
    try:
        result = CliRunner().invoke(
            app,
            [
                "case",
                "run",
                task_id_for_row(row),
                "--catalog",
                str(catalog),
                "--result-dir",
                str(results),
            ],
        )
        assert result.exit_code == 2, result.output
        assert "Injected ground truth does not match" in result.output
        (run_file,) = results.glob("*/run.json")
        run = json.loads(run_file.read_text())
        assert run["status"] == "error"
        assert run["session_id"] not in {
            item["session_id"] for item in SessionStore().list_running_sessions()
        }
        with closing(docker.from_env()) as client:
            assert not any(
                run["lab_name"] in container.name
                for container in client.containers.list(all=True)
            )
    finally:
        # Target only sessions created under this test's results directory.
        for run_file in results.glob("*/run.json"):
            run = json.loads(run_file.read_text())
            close_session(session_id=run["session_id"], session_dir=run_file.parent)
