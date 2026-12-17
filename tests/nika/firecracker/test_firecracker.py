"""Unit tests for nika.firecracker settings, routing and naming (no VM needed)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from nika.firecracker import image
from nika.remote.client import RemoteError, RemoteTimeoutError
from nika.remote.config import (
    RemoteConfig,
    is_remote_enabled,
    load_remote_config,
    remote_override,
)
from nika.run_config.loader import set_run_config
from nika.run_config.schema import FirecrackerSettings, RunConfig

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("verify", [False, True])
def test_restored_images_resume_protocols_and_keep_case_fault_checks(injected, verify):
    from types import SimpleNamespace

    from nika.firecracker.trial import TrialLab

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"verify_after_restore": verify}}}}
        )
    )
    lab = TrialLab({}, trial_key="owned", owner="test")
    lab.image = SimpleNamespace(session_id="image", key="healthy")
    if injected:
        lab.case = SimpleNamespace(
            session_id="injected", key="case", has_symptom_baseline=True
        )
    with (
        patch(
            "nika.remote.workflows.remote_rebind_session", return_value="trial"
        ) as rebind,
        patch("nika.remote.client.RemoteClient") as client,
        patch("nika.firecracker.trial._record_trial_timings"),
    ):
        client.return_value.symptom.return_value = {"ok": True}
        client.return_value.verify_session.return_value = {
            "ready": True,
            "verified": False,
        }
        assert lab.attach(session_id="trial") == "trial"
    assert rebind.call_args.kwargs["restore_runtime"] is True
    assert client.return_value.symptom.call_count == int(injected)
    assert client.return_value.verify_session.call_count == int(verify and not injected)
    if injected:
        assert (
            client.return_value.symptom.call_args.kwargs["baseline_session"]
            == "injected"
        )
    if verify and not injected:
        assert client.return_value.verify_session.call_args.kwargs["timeout"] > 0
    client.return_value.fault_artifact.assert_not_called()


def test_case_symptom_timeout_closes_session(monkeypatch):
    from types import SimpleNamespace

    from nika.firecracker import trial

    lab = trial.TrialLab({}, trial_key="owned", owner="test")
    lab.image = image.LabImage("healthy", lab.dir, "image")
    lab.case = trial.CaseImage("injected", lab.dir, lab.image, "case", True)
    # One unsuccessful request consumes part of the budget and the retry
    # consumes the remainder. No request starts after the deadline.
    clock = iter([0.0, 0.0, 0.0, 1.0, 2.0, 3.0, 3.0])
    monkeypatch.setattr(
        trial,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None),
    )
    monkeypatch.setattr(trial, "CASE_SYMPTOM_READY_SEC", 3.0)
    with (
        patch("nika.remote.workflows.remote_rebind_session", return_value="trial"),
        patch("nika.remote.client.RemoteClient") as client,
        patch("nika.execution.session_close.close_session") as close,
    ):
        symptom = client.return_value.symptom
        symptom.return_value = {"ok": False, "payload": {"error": "no expired TLS"}}
        with pytest.raises(trial.VmmError, match="within 3s.*no expired TLS"):
            lab.attach(session_id="trial")
        assert [call.kwargs["timeout"] for call in symptom.call_args_list] == [3, 1]
    close.assert_called_once_with(session_id="trial", undeploy=False, status="error")


@pytest.mark.parametrize("replaced", [False, True])
def test_failed_case_build_retires_only_its_own_mirror(tmp_path, replaced):
    from contextlib import nullcontext

    from nika.firecracker import case, trial
    from nika.utils.session_store import SessionStore

    store = SessionStore()
    lab = trial.TrialLab({}, trial_key="case-demo", owner="test")
    lab.image = image.LabImage("healthy", tmp_path, "image")

    def rebind(_old, *, new_session_id, agent_session_id, session_dir, **kwargs):
        store.create_session(
            {
                "session_id": new_session_id,
                "agent_session_id": agent_session_id,
                "session_dir": session_dir,
                "remote": True,
            }
        )
        return new_session_id

    def baseline(session_id, *, task):
        if replaced:
            original = store.get_session(session_id)
            store.delete_session(session_id)
            store.create_session({**original, "agent_session_id": "other"})
        return {"ok": False}

    with (
        patch.object(trial, "TrialLab", return_value=nullcontext(lab)),
        patch("nika.remote.workflows.remote_rebind_session", side_effect=rebind),
        patch("nika.remote.client.RemoteClient") as client,
    ):
        client.return_value.verify_session.return_value = {"ready": True}
        client.return_value.symptom_baseline.side_effect = baseline
        row = {"scenario": "dc_clos", "topo_size": "s", "failure": "link_down"}
        with pytest.raises(RuntimeError, match="Healthy symptom baseline failed"):
            case._build_case(tmp_path, "demo", row)
    if replaced:
        assert store.get_session("case-demo")["agent_session_id"] == "other"
    else:
        assert not store.is_running("case-demo")


def test_multi_fault_rows_use_healthy_images():
    from nika.firecracker.case import wants_case_image

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"case_images": True}}}}
        )
    )
    assert not wants_case_image({"failure": "link_down+tls_certificate_expired"})


def test_scheduled_trials_restore_uninjected_workloads_at_their_planned_start():
    from nika.firecracker.case import wants_case_image

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"case_images": True}}}}
        )
    )
    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "link_down",
        "traffic": {"pattern": "incast"},
        "schedule": {
            "agent_start": 0,
            "events": [
                {"traffic": "business", "at": 10},
                {"traffic": "background", "at": 20},
                {
                    "failure": "link_down",
                    "inject": {"host_name": "client_0", "intf_name": "eth0"},
                    "at": 30,
                },
            ],
        },
    }
    assert not wants_case_image(row)
    params = image.variant_for_row(row)
    assert image.vm_memory_mib(params) == 8192
    assert params["defer_business_traffic"] is True
    assert params["defer_background_traffic"] is True
    static = {key: value for key, value in row.items() if key != "schedule"}
    assert wants_case_image(static)
    assert "defer_business_traffic" not in image.variant_for_row(static)
    assert (
        image.variant_for_row(
            {**row, "schedule": {**row["schedule"], "agent_start": 99}}
        )
        == params
    )


@pytest.mark.parametrize("token_fails", [False, True])
def test_restored_vm_preserves_guest_clock_and_reads_token(
    tmp_path, monkeypatch, token_fails
):
    from nika.firecracker import base, trial

    lab = trial.TrialLab({}, trial_key="clock-test", owner="test")
    lab.image = image.LabImage("healthy", tmp_path / "image", "image")
    lab.dir = tmp_path / "restored"
    ready = MagicMock()

    def read_token(uds, command, *, timeout):
        ready.assert_called_once()
        assert uds == lab.dir / trial.VSOCK
        assert command == f"cat {base.GUEST_REPO}/remote_token 2>/dev/null || true"
        if token_fails:
            raise trial.VmmError("Token read failed")
        return "guest-secret\n"

    settings = FirecrackerSettings(huge_pages=False)
    monkeypatch.setattr(trial, "firecracker_settings", lambda: settings)
    clone = MagicMock()
    monkeypatch.setattr(trial, "_clone", clone)
    monkeypatch.setattr(trial, "firecracker_binary", lambda: "firecracker")
    monkeypatch.setattr(trial, "Firecracker", MagicMock())
    monkeypatch.setattr(trial, "wait_http_ok", ready)
    monkeypatch.setattr(trial, "VsockForwarder", MagicMock())
    monkeypatch.setattr(base, "guest_exec", read_token)
    # Any separate clock adjustment would invalidate live service PID files.
    monkeypatch.setattr(trial, "guest_exec", read_token, raising=False)
    with patch.object(trial, "remote_override") as expose:
        if token_fails:
            with pytest.raises(trial.VmmError, match="Token read failed"):
                lab._restore()
            expose.assert_not_called()
        else:
            lab._restore()
            assert expose.call_args.args[0].token == "guest-secret"
    clone.assert_called_once_with(lab.image.path / trial.DISK, lab.dir / trial.DISK)


def test_firecracker_settings_default_off_and_validated() -> None:
    assert RunConfig().nika.execution.mode == "native"
    assert FirecrackerSettings().case_images is False
    with pytest.raises(ValidationError):
        FirecrackerSettings(vm_memory="8G")
    with pytest.raises(ValidationError):
        FirecrackerSettings(vm_memory_overrides={"isp_pdh": "20480MiB"})
    with pytest.raises(ValidationError):
        FirecrackerSettings(vm_cpus_overrides={"isp_pdh": 0})
    assert FirecrackerSettings().vm_memory_overrides == {}
    assert FirecrackerSettings().vm_cpus_overrides == {}
    set_run_config(RunConfig())
    assert image.vm_memory_mib({"scenario": "dc_clos"}) == 8192
    assert image.vm_cpus({"scenario": "isp_pdh"}) == 12
    assert image.vm_cpus({"scenario": "campus_lan"}) == 4
    set_run_config(
        RunConfig.model_validate(
            {
                "nika": {
                    "execution": {"firecracker": {"vm_cpus_overrides": {"isp_pdh": 8}}}
                }
            }
        )
    )
    assert image.vm_cpus({"scenario": "isp_pdh"}) == 8
    assert image.vm_cpus({"scenario": "isp_di-yuan"}) == 12


def test_vm_memory_follows_the_router_platform_a_variant_deploys() -> None:
    """Router platforms size their VMs; configured overrides win over both sizes."""
    pdh = {"scenario": "isp_pdh", "backend": "containerlab", "igp": "isis"}
    sonic = {**pdh, "device_profile": "sonic"}
    srl = {**pdh, "device_profile": "nokia_srlinux"}
    set_run_config(RunConfig())
    # 11 routers and 11 hosts: 2 GiB + 11 x 256 MiB + 11 x 64 MiB -> 6 GiB.
    assert image.vm_memory_mib(sonic) == 6 * 1024
    # The same graph on SR Linux needs 11 x 1.5 GiB.
    assert image.vm_memory_mib(srl) == 20 * 1024
    assert image.vm_memory_mib({"scenario": "min3clos"}) == 8 * 1024
    # 1 guest vCPU + 11 x 250 millicores -> 4; SR Linux 11 x 1 vCPU -> 12.
    assert image.vm_cpus(sonic) == 4
    assert image.vm_cpus(srl) == 12
    assert image.vm_cpus({"scenario": "min3clos"}) == 4
    min3clos_sonic = {"scenario": "min3clos", "device_profile": "sonic"}
    min3clos_srl = {"scenario": "min3clos", "device_profile": "nokia_srlinux"}
    # Three routers plus two hosts: the platform formula is under the 8 GiB /
    # 4 vCPU min3clos floor, so named profiles keep that floor.
    assert image._platform_nodes(json.dumps(min3clos_sonic, sort_keys=True)) == (3, 2)
    assert image._platform_nodes(json.dumps(min3clos_srl, sort_keys=True)) == (3, 2)
    assert image.vm_memory_mib(min3clos_sonic) == 8 * 1024
    assert image.vm_memory_mib(min3clos_srl) == 8 * 1024
    assert image.vm_cpus(min3clos_sonic) == 4
    assert image.vm_cpus(min3clos_srl) == 4
    run_config = RunConfig()
    run_config.nika.execution.firecracker.vm_memory_overrides = {
        "isp_pdh": "12GiB",
        "isp_pdh@sonic": "3GiB",
    }
    run_config.nika.execution.firecracker.vm_cpus_overrides = {
        "isp_pdh": 8,
        "isp_pdh@sonic": 2,
    }
    set_run_config(run_config)
    assert image.vm_memory_mib(sonic) == 3 * 1024
    assert image.vm_memory_mib(srl) == 12 * 1024
    assert image.vm_cpus(sonic) == 2
    assert image.vm_cpus(srl) == 8


@pytest.mark.parametrize("profile", ["sonic", "nokia_srlinux"])
@pytest.mark.parametrize("scenario", ["dc_clos", "isp_pdh"])
def test_monitored_containerlab_variants_can_be_sized_before_render(scenario, profile):
    from nika.telemetry import TELEMETRY_KINDS

    params = image.variant(
        scenario=scenario,
        backend="containerlab",
        device_profile=profile,
        telemetry=TELEMETRY_KINDS,
    )
    assert image.vm_memory_mib(params) > image.GUEST_BASE_MIB
    assert image.vm_cpus(params) > 0


@pytest.mark.parametrize(
    "scenario", ["isp_pioro40", "isp_sun", "isp_cost266", "isp_zib54", "isp_geant"]
)
def test_monitored_frr_vm_outgrows_the_small_lab_default(scenario):
    """Large FRR labs with exporters exhausted the 4 GiB guest after verification."""
    from nika.telemetry import TELEMETRY_KINDS

    params = image.variant(
        scenario=scenario,
        backend="kathara",
        device_profile="frr",
        igp="ospf",
        bgp_mode="ebgp",
        telemetry=TELEMETRY_KINDS,
    )
    set_run_config(RunConfig())
    assert image.vm_memory_mib(params) > 4 * 1024
    run_config = RunConfig()
    run_config.nika.execution.firecracker.vm_memory_overrides = {scenario: "3GiB"}
    set_run_config(run_config)
    assert image.vm_memory_mib(params) == 3 * 1024


@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_controller_memory_budget_is_preserved_in_the_vm(size):
    from nika.telemetry import TELEMETRY_KINDS

    params = image.variant(
        scenario="sdn_l3_clos", topo_size=size, telemetry=TELEMETRY_KINDS
    )
    set_run_config(RunConfig())
    env = image._platform_environment(json.dumps(params, sort_keys=True))
    required = image.GUEST_BASE_MIB + 3072 + (len(env.machine_identities) - 1) * 64
    assert image.vm_memory_mib(params) >= required
    run_config = RunConfig()
    run_config.nika.execution.firecracker.vm_memory_overrides = {"sdn_l3_clos": "3GiB"}
    set_run_config(run_config)
    assert image.vm_memory_mib(params) == 3 * 1024


def test_telemetry_infrastructure_memory_budget_is_preserved_in_the_vm():
    from nika.runtime.spec import NodeRole
    from nika.telemetry import TELEMETRY_KINDS

    params = image.variant(scenario="isp_geant", telemetry=TELEMETRY_KINDS)
    set_run_config(RunConfig())
    env = image._platform_environment(json.dumps(params, sort_keys=True))
    infrastructure = [
        name
        for name, identity in env.machine_identities.items()
        if identity.role == NodeRole.INFRASTRUCTURE
    ]
    assert len(infrastructure) == 2
    required = image.GUEST_BASE_MIB + 1024 + 256
    required += (
        len(env.machine_identities) - len(infrastructure)
    ) * image.NODE_MEMORY_MIB
    assert image.vm_memory_mib(params) >= required
    assert image.vm_memory_mib(params) > 4 * 1024


@pytest.mark.parametrize("profile", ["routeros", "iosxr"])
@pytest.mark.parametrize("scenario", ["isp_polska", "dc_clos", "enterprise_branch"])
def test_platform_vm_has_room_for_native_deployment_admission(scenario, profile):
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.telemetry import TELEMETRY_KINDS
    from nika.telemetry.lifecycle import apply_telemetry

    params = {"scenario": scenario, "device_profile": profile, "backend": "kathara"}
    if scenario.startswith("isp_"):
        params.update(igp="ospf", bgp_mode="ebgp")
    else:
        params["topo_size"] = "s"
    env = get_net_env_instance(
        scenario, **{key: value for key, value in params.items() if key != "scenario"}
    )
    apply_telemetry(env, TELEMETRY_KINDS)
    params = image.variant(**params, telemetry=TELEMETRY_KINDS)
    set_run_config(RunConfig())
    usable = (image.vm_memory_mib(params) - image.GUEST_BASE_MIB) * 2**20
    assert usable >= env.native_lab_memory()
    assert image.vm_memory_mib(params) * 2**20 - env.native_lab_memory() >= 2 * 1024**3


@pytest.mark.parametrize("telemetry", [None, [], ["syslog", "prometheus", "syslog"]])
def test_lab_image_deployment_keeps_task_telemetry(telemetry):
    from nika.remote.protocol import EnvStartRequest

    row = {"scenario": "campus_lan", "topo_size": "s"}
    if telemetry is not None:
        row["telemetry"] = telemetry
    request = EnvStartRequest(**image.variant_for_row(row))
    assert request.telemetry == sorted(set(telemetry or []))


def test_override_routes_lab_ops_and_maps_gateway_port() -> None:
    assert is_remote_enabled() is False
    cfg = RemoteConfig(
        enabled=True,
        url="http://127.0.0.1:41000",
        artifact_root="",
        gateway_ports={8800: 41001},
        gateway_host="host.docker.internal",
        disposable_lab=True,
    )
    with remote_override(cfg):
        assert is_remote_enabled() is True
        assert load_remote_config() is cfg
        assert cfg.gateway_url(8800) == "http://host.docker.internal:41001"
        with pytest.raises(RuntimeError):
            with remote_override(cfg):
                pass
    assert is_remote_enabled() is False


def test_disposable_lab_closes_without_undeploy() -> None:
    from nika.remote import workflows

    client = MagicMock()
    client.config.disposable_lab = True
    session = MagicMock(
        session_id="s1", session_dir="/tmp/s1", remote=True, agent_session_id=None
    )
    with (
        patch.object(workflows, "RemoteClient", return_value=client),
        patch.object(workflows, "Session", return_value=session),
        patch.object(workflows, "_pull_and_fix_local"),
        patch.object(workflows, "SessionStore") as store,
    ):
        store.return_value.get_session.return_value = dict(
            session_id="s1", remote=True, session_dir="/tmp/s1", agent_session_id=None
        )
        session.load_running_session.return_value = session
        workflows.remote_close_session("s1", undeploy=True)
    client.close_session.assert_called_once_with("s1", undeploy=False, stop_all=False)


def test_image_key_tracks_variant_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    set_run_config(RunConfig())
    params = image.variant(scenario="dc_clos", topo_size="s", igp=None)
    assert params == {"scenario": "dc_clos", "topo_size": "s"}
    monkeypatch.setattr(image, "base_manifest", lambda: {"id": "base-1"})
    monkeypatch.setattr(image, "code_fingerprint", lambda: "a")
    monkeypatch.setattr(image, "firecracker_binary", lambda: "/fc")
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-1")
    key = image.image_key(params)
    assert key == image.image_key(dict(params))
    monitored = image.variant(**params, telemetry=["syslog", "pingmesh", "syslog"])
    assert key != image.image_key(monitored)
    assert image.image_key(monitored) == image.image_key(
        image.variant(**params, telemetry=["pingmesh", "syslog"])
    )
    assert key != image.image_key({**params, "topo_size": "m"})
    monkeypatch.setattr(image, "code_fingerprint", lambda: "b")
    assert key != image.image_key(params)
    # A rebuilt base image gets a new id and invalidates every lab image.
    monkeypatch.setattr(image, "code_fingerprint", lambda: "a")
    monkeypatch.setattr(image, "base_manifest", lambda: {"id": "base-2"})
    assert key != image.image_key(params)
    # A lab image restores only with the Firecracker binary that saved it.
    monkeypatch.setattr(image, "base_manifest", lambda: {"id": "base-1"})
    assert key == image.image_key(params)
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-2")
    assert key != image.image_key(params)
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-1")
    assert key == image.image_key(params)
    # Enabling FIB verification must select an image with a saved digest.
    with monkeypatch.context() as fib:
        fib.setenv("NIKA_FIRECRACKER_VERIFY_FIB", "1")
        assert key != image.image_key(params)
    set_run_config(
        RunConfig.model_validate(
            {
                "nika": {
                    "execution": {"firecracker": {"vm_cpus_overrides": {"dc_clos": 8}}}
                }
            }
        )
    )
    assert key != image.image_key(params)


def test_image_build_liveness_protects_running_builds() -> None:
    import os
    import socket

    host = socket.gethostname()
    alive = {"pid": os.getpid(), "host": host}
    assert image._builder_alive(alive) is True
    assert image._builder_alive({**alive, "pid": 0}) is False
    # Builds on another host cannot be checked here; never treat them as abandoned.
    assert image._builder_alive({**alive, "host": "elsewhere"}) is True


def test_remote_gateway_yields_the_port_this_host_dials() -> None:
    from nika.remote.client import RemoteClient
    from nika.remote.protocol import McpAttachResponse

    cfg = RemoteConfig(
        enabled=True,
        url="http://127.0.0.1:41000",
        artifact_root="",
        gateway_ports={8800: 41001},
    )
    client = RemoteClient(cfg)
    attach = McpAttachResponse(
        session_id="s1", gateway_port=8800, gateway_base_url="http://0.0.0.0:8800"
    )
    with patch.object(client, "_request", return_value=attach.model_dump()):
        url = client.mcp_attach("s1").gateway_base_url
    # E2B tunnels dial the agent URL's host and port from this host: both must
    # point at the local forwarder, not the lab VM's gateway port.
    assert url == "http://127.0.0.1:41001"


def test_engine_gateway_reuses_the_forwarded_port():
    forward = MagicMock(return_value=41001)
    cfg = RemoteConfig(
        enabled=True,
        url="http://127.0.0.1:41000",
        artifact_root="",
        forward_gateway=forward,
    )
    assert cfg.gateway_url(32891) == "http://127.0.0.1:41001"
    assert cfg.gateway_url(32891) == "http://127.0.0.1:41001"
    forward.assert_called_once_with(32891)


def test_gateway_route_follows_the_sandbox_runtime() -> None:
    from nika.agents.sandbox.backend import backend_class
    from nika.firecracker.trial import gateway_route

    # Host agents and E2B tunnels dial the forwarder on this host's loopback.
    assert gateway_route(None) == ("127.0.0.1", None)
    e2b = backend_class("e2b")
    assert gateway_route(e2b.gateway_agent_host, bind_host=e2b.gateway_bind_host) == (
        "127.0.0.1",
        None,
    )
    # Docker Sandboxes reach this host through their bridge name.
    sbx = backend_class("sbx")
    assert gateway_route(sbx.gateway_agent_host, bind_host=sbx.gateway_bind_host) == (
        "0.0.0.0",
        "host.docker.internal",
    )


def test_guest_exec_frames_stdin_and_reports_status(tmp_path) -> None:
    """The host side of nika-guest-exec: vsock handshake, sized stdin, exit status."""
    import base64
    import socket
    from concurrent.futures import ThreadPoolExecutor

    from nika.firecracker import vmm

    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    uds = deep / "vsock.sock"
    assert len(str(uds)) > 108

    def fake_guest() -> None:
        for _ in range(2):
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(10)
                assert stream.readline() == f"CONNECT {vmm.EXEC_PORT}\n".encode()
                conn.sendall(b"OK 1\n")
                script = base64.b64decode(stream.readline()).decode()
                data = stream.read(int(stream.readline()))
                status = 0 if script == "cat" else 3
                # A background job may still print after the status line.
                conn.sendall(data + f"\n__nika_exit={status}\nlate output\n".encode())

    with socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor(1) as pool:
        with vmm.unix_path(uds) as name:
            server.bind(name)
        assert uds.exists()
        server.settimeout(10)
        server.listen(2)
        guest = pool.submit(fake_guest)
        assert vmm.guest_exec(uds, "cat", stdin=b"payload") == "payload"
        with pytest.raises(vmm.VmmError, match=r"failed \(3\)"):
            vmm.guest_exec(uds, "false")
        guest.result()


def test_case_read_ahead_skips_sparse_holes(tmp_path) -> None:
    """Only base file data needs warming before applying a case diff."""
    import os

    from nika.firecracker.uffd import _data_extents

    path = tmp_path / "mem"
    mib = 1 << 20
    with open(path, "wb") as fh:
        fh.truncate(64 * mib)
        for offset in (0, 32 * mib):
            fh.seek(offset)
            fh.write(b"x" * mib)
    with open(path, "rb") as fh:
        extents = list(_data_extents(fh.fileno()))
    # Filesystems round extents to their block size; the data must be inside them.
    assert len(extents) == 2
    assert extents[0][0] == 0 and extents[0][1] >= mib
    assert extents[1][0] <= 32 * mib < extents[1][1] < 64 * mib
    assert sum(end - start for start, end in extents) < 8 * mib
    assert os.path.getsize(path) == 64 * mib


@pytest.mark.parametrize("with_diff", [False, True])
def test_demand_restore_copies_only_faulted_pages(tmp_path, with_diff):
    """A fault sees the overlay after a retry; a page the guest freed reads zeros.

    The copy only succeeds once the server has read the guest's remove event,
    so a server that retries without reading events would never finish.
    """
    import array
    import ctypes
    import errno
    import os
    import socket
    import struct

    from nika.firecracker import memdiff, uffd

    size = memdiff.BLOCK
    base, case, diff = (tmp_path / name for name in ("base", "case", "diff"))
    with base.open("wb") as stream:
        stream.write(b"base")
        stream.truncate(size * 2)
    if with_diff:
        case.write_bytes(base.read_bytes())
        with case.open("r+b") as stream:
            stream.seek(size)
            stream.write(b"case")
        memdiff.encode(base, case, diff)

    def fault(address):
        return struct.pack("B15xQ8x", uffd.UFFD_EVENT_PAGEFAULT, address)

    events = [
        fault(3 * size + 17),
        struct.pack("B7xQQ8x", uffd.UFFD_EVENT_REMOVE, size, 2 * size),
        fault(size),
        b"",  # Firecracker exited
    ]
    userfault = tmp_path / "userfault"
    userfault.touch()
    read = os.read
    layout = [
        {"base_host_virt_addr": size, "offset": 0, "size": size, "page_size": size},
        {
            "base_host_virt_addr": 3 * size,
            "offset": size,
            "size": size,
            "page_size": size,
        },
    ]
    attempts = []

    def copy_page(fd, request, buf, mutate):
        assert request == uffd.UFFDIO_COPY
        dst, src, length = struct.unpack_from("QQQ", buf)
        attempts.append((dst, length, ctypes.string_at(src, 4)))
        if len(events) == 3:
            raise BlockingIOError(errno.EAGAIN, "guest memory is changing")

    with (
        userfault.open("rb") as stream,
        patch.object(
            os,
            "read",
            lambda fd, n: events.pop(0) if fd == stream.fileno() else read(fd, n),
        ),
        patch.object(socket, "socket") as server,
        patch.object(uffd.fcntl, "ioctl", copy_page),
    ):
        rights = array.array("i", [stream.fileno()]).tobytes()
        conn = MagicMock()
        server.return_value.accept.return_value = conn, None
        conn.recvmsg.return_value = (
            json.dumps(layout).encode(),
            [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)],
            0,
            None,
        )
        uffd.serve(str(tmp_path / "sock"), str(base), str(diff) if with_diff else None)
    faulted = (3 * size, size, b"case" if with_diff else bytes(4))
    assert attempts == [faulted, faulted, (size, size, bytes(4))]
    assert base.read_bytes()[size : size + 4] == bytes(4)


def test_scheduler_groups_trials_by_variant() -> None:
    from types import SimpleNamespace

    from nika.firecracker.schedule import group_by_variant

    set_run_config(RunConfig())
    rows = [
        {"scenario": "dc_clos", "topo_size": "s", "failure": "a"},
        {"scenario": "campus_lan", "topo_size": "s", "failure": "b"},
        {"scenario": "dc_clos", "topo_size": "s", "failure": "c"},
        {"scenario": "dc_clos", "topo_size": "m", "failure": "d"},
    ]
    ordered = group_by_variant([SimpleNamespace(row=r) for r in rows])
    assert [t.row["failure"] for t in ordered] == ["a", "c", "b", "d"]


def test_hugepage_need_reserves_the_whole_vm() -> None:
    from nika.firecracker import schedule

    row = {"scenario": "campus_lan", "topo_size": "s"}
    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"huge_pages": False}}}}
        )
    )
    assert schedule.hugepage_need_mib(row) == 0
    set_run_config(
        RunConfig.model_validate(
            {
                "nika": {
                    "execution": {
                        "firecracker": {
                            "huge_pages": True,
                            "vm_memory": "1GiB",
                            "vm_memory_overrides": {"k8s_lab": "8GiB"},
                        }
                    }
                }
            }
        )
    )
    assert schedule.hugepage_need_mib(row) == 4096
    assert (
        schedule.hugepage_need_mib(
            {**row, "telemetry": ["pingmesh", "prometheus", "netflow", "syslog"]}
        )
        == 5120
    )
    assert schedule.hugepage_need_mib({"scenario": "k8s_lab"}) == 8192


def test_firecracker_runs_have_no_heavy_tier() -> None:
    from types import SimpleNamespace

    from nika.release.resource_class import CLASS_LIGHT
    from nika.workflows.benchmark.admit import resource_class

    trial = SimpleNamespace(row={"scenario": "k8s_lab"}, case_key="k", task=None)
    set_run_config(RunConfig())
    assert resource_class(trial) != CLASS_LIGHT
    set_run_config(
        RunConfig.model_validate({"nika": {"execution": {"mode": "firecracker"}}})
    )
    assert resource_class(trial) == CLASS_LIGHT


def test_memory_diff_round_trips_changed_pages(tmp_path) -> None:
    import mmap
    import os

    from nika.firecracker import memdiff

    page = memdiff.PAGE
    base, case, diff = tmp_path / "base", tmp_path / "case", tmp_path / "diff"
    size = 3 * memdiff.BLOCK  # three 2 MiB blocks
    with open(base, "wb") as fh:
        fh.truncate(size)
        fh.write(os.urandom(page * 4))  # data, then a hole
    original = base.read_bytes()
    changed = bytearray(original)
    changed[page : page + 3] = b"abc"  # inside the data
    changed[memdiff.BLOCK + 5 * page] = 7  # inside the base file's hole
    changed[0:page] = bytes(page)  # data page zeroed
    case.write_bytes(bytes(changed))

    sizes = memdiff.encode(base, case, diff)
    assert sizes["pages"] == 3
    assert [p for p, _ in memdiff.pages(diff)] == [0, 1, memdiff.BLOCK // page + 5]
    with open(base, "rb") as fh:
        mm = mmap.mmap(
            fh.fileno(),
            0,
            flags=mmap.MAP_PRIVATE,
            prot=mmap.PROT_READ | mmap.PROT_WRITE,
        )
    assert memdiff.apply(mm, diff) == 3
    assert mm[:] == bytes(changed)
    assert base.read_bytes() == original  # the lab image file is never written


def test_case_images_follow_lab_image_and_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from nika.firecracker import case

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"case_images": True}}}}
        )
    )
    monkeypatch.setattr(case, "image_key", lambda params: "img-1")
    row = {
        "scenario": "dc_clos",
        "topo_size": "s",
        "failure": "link_down",
        "inject": {"host_name": "leaf_1"},
        "root_causes": [{"resource": {"kind": "node", "node": "leaf_1"}}],
    }
    key = case.case_key(row)
    assert key == case.case_key(dict(row))
    assert key != case.case_key({**row, "inject": {"host_name": "leaf_2"}})
    monkeypatch.setattr(case, "image_key", lambda params: "img-2")
    assert key != case.case_key(row)  # a new lab image needs new case images
    assert case.wants_case_image(row)
    assert not case.wants_case_image({**row, "failure": "healthy"})
    set_run_config(RunConfig())
    assert not case.wants_case_image(row)


def test_root_is_under_the_checkout_and_compresses_images(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    import nika.config
    from nika.firecracker import config

    set_run_config(RunConfig())
    assert config.firecracker_settings().root == "runtime/firecracker"
    monkeypatch.setattr(nika.config, "REPO_ROOT", tmp_path)
    root = config.firecracker_root()
    assert root == tmp_path / "runtime" / "firecracker"
    assert (root / "images").is_dir() and (root / "trials").is_dir()
    try:
        flags = tuple(
            os.getxattr(root / name, "btrfs.compression")
            for name in ("images", "trials")
        )
    except OSError:
        return  # not btrfs (e.g. tmpfs): compression is not set
    assert flags == (b"zstd", b"none")


def test_case_image_needs_the_lab_image_build_it_was_taken_from(tmp_path) -> None:
    import json

    from nika.firecracker import case

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"root": str(tmp_path)}}}}
        )
    )
    lab = tmp_path / "images" / "lab1"
    lab.mkdir(parents=True)
    (lab / "meta.json").write_text(json.dumps({"session_id": "s", "created": 1.0}))
    kept = tmp_path / "cases" / "case1"
    kept.mkdir(parents=True)
    (kept / "case.json").write_text(
        json.dumps({"image": "lab1", "image_created": 1.0, "session_id": "c"})
    )
    assert case._ready_case("case1") is not None
    # The lab image was rebuilt under the same key: its memory differs.
    (lab / "meta.json").write_text(json.dumps({"session_id": "s", "created": 2.0}))
    assert case._ready_case("case1") is None


def test_guest_plugin_does_not_require_activation_in_image_only_store(monkeypatch):
    from types import SimpleNamespace

    from nika.firecracker import base

    monkeypatch.setattr(
        base.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="")
    )
    monkeypatch.setattr(base.platform, "machine", lambda: "x86_64")
    required = [
        "kathara/katharanp:amd64",
        "kathara/katharanp_p2p:amd64",
    ]
    assert base._host_plugins() == required
    monkeypatch.setattr(
        base.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            stdout="kathara/katharanp:amd64 true\nkathara/katharanp_p2p:pinned true\n"
            "kathara/katharanp_vde:amd64 true\n"
        ),
    )
    assert base._host_plugins() == [*required, "kathara/katharanp_p2p:pinned"]


def test_pinned_trials_share_images_by_engine_and_size_and_keep_deploy_limits(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    from nika.benchmark_engine.protocol import TaskInfo
    from nika.firecracker.engine import engine_variant
    from nika.firecracker.schedule import group_by_variant, trial_variant
    from nika.workflows.benchmark.admit import resource_class
    from nika.workflows.benchmark.trials import expand_task_trials

    set_run_config(
        RunConfig.model_validate(
            {
                "nika": {
                    "execution": {
                        "mode": "firecracker",
                        "firecracker": {"vm_memory_overrides": {"large_lab": "9GiB"}},
                    }
                }
            }
        )
    )
    tasks = [
        TaskInfo(task_id=name, scenario=name, label=name, resource_class="clab")
        for name in ("first", "large_lab", "last")
    ]
    pin = dict(image="sha256:abc", release="sample", split="test", images=["lab"])
    trials = [
        replace(t, engine_vm=engine_variant(**pin, scenario=t.task.scenario))
        for t in expand_task_trials(tasks, 1)
    ]
    assert all(t.row is None and resource_class(t) == "clab" for t in trials)
    assert group_by_variant(trials) == [trials[0], trials[2], trials[1]]
    assert image.vm_memory_mib(trial_variant(trials[1])) == 9 * 1024
    # Preflight and pinned snapshots have no deployed network to fingerprint.
    preflight = engine_variant(**pin)
    assert preflight == trial_variant(trials[0])
    monkeypatch.setattr(image, "firecracker_binary", lambda: "/fc")
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-1")
    monkeypatch.setattr(image, "code_fingerprint", lambda: "a")
    monkeypatch.setattr(image, "base_manifest", lambda name: {"id": name})
    monkeypatch.delenv("NIKA_FIRECRACKER_VERIFY_FIB", raising=False)
    key = image.image_key(preflight)
    monkeypatch.setenv("NIKA_FIRECRACKER_VERIFY_FIB", "1")
    assert image.image_key(preflight) == key

    monkeypatch.setattr(image, "images_dir", lambda: tmp_path)
    prepared = tmp_path / "ready"
    prepared.mkdir()
    (prepared / image.DISK).touch()
    (prepared / image.META).write_text(
        json.dumps(
            {
                "base": "system",
                "session_id": "",
                "variant": trial_variant(trials[0]),
            }
        )
    )
    assert (
        image._engine_disk(trial_variant(trials[1])["engine"], "system")
        == prepared / image.DISK
    )
    assert image._engine_disk({**pin, "image": "sha256:def"}, "system") is None
    assert image._engine_disk(pin, "other") is None


@pytest.mark.parametrize(
    "options,reason",
    [
        ({"remote": {"enabled": True, "url": "http://lab"}}, "NIKA Remote"),
        ({"execution": {"firecracker": {"case_images": True}}}, "case_images"),
    ],
)
def test_pinned_vm_rejects_conflicting_lab_modes(tmp_path, options, reason):
    from nika.benchmark_engine import EngineUnsupported
    from nika.workflows.benchmark.engine_lifecycle import release_engine

    options.setdefault("execution", {})["mode"] = "firecracker"
    set_run_config(RunConfig.model_validate({"nika": options}))
    with (
        pytest.raises(EngineUnsupported, match=reason),
        release_engine({"tag": "commit"}, results_root=tmp_path, name="sample"),
    ):
        pytest.fail("conflicting settings must fail before a VM starts")


def test_discarded_engine_trial_only_cleans_the_host_sandbox(tmp_path):
    from nika.workflows.benchmark.engine_lifecycle import stop_recorded_trial

    trial = tmp_path / "trials" / "owned"
    trial.mkdir(parents=True)
    (tmp_path / "run.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "provenance": {
                    "engine": {"image": "sha256:" + "a" * 64, "firecracker": True}
                },
            }
        )
    )
    (trial / "run.json").write_text(json.dumps({"engine": {}, "status": "running"}))
    with patch("nika.execution.session_close.cleanup_session_sandbox") as cleanup:
        assert stop_recorded_trial("owned", trial, status="aborted")
        cleanup.assert_called_once()
    assert json.loads((trial / "run.json").read_text())["status"] == "aborted"


@pytest.mark.parametrize(
    ("error", "close_fails", "replaced"),
    [
        (RemoteTimeoutError("read timed out"), False, False),
        (RemoteError("Unexpected symptom response shape"), False, False),
        (RemoteTimeoutError("guest hung"), True, False),
        (RemoteTimeoutError("guest hung"), True, True),
    ],
)
def test_attach_case_check_failure_cleans_owned_mirror(
    tmp_path, error, close_fails, replaced
) -> None:
    """Timeout or malformed response during Firecracker case check cleans the owned mirror."""
    from types import SimpleNamespace

    from nika.firecracker.trial import TrialLab
    from nika.utils.session_store import SessionStore

    store, mirror_dir, sid = SessionStore(), tmp_path / "trial-case", "fc-case-check"
    mirror_dir.mkdir()

    def _fake_rebind(*args, **kwargs):
        store.create_session(
            {
                "session_id": sid,
                "agent_session_id": "agent-original",
                "session_dir": str(mirror_dir),
                "remote": True,
            }
        )
        return sid

    lab = TrialLab({}, trial_key=sid, owner="test")
    lab.image = SimpleNamespace(session_id="image")
    lab.case = SimpleNamespace(
        session_id="injected", key="case-1", has_symptom_baseline=True
    )

    def _fake_close(*, session_id, undeploy, status):
        assert (session_id, undeploy, status) == (sid, False, "error")
        if close_fails:
            if replaced:
                store.delete_session(sid, status="finished")
                other = tmp_path / "other"
                other.mkdir()
                store.create_session(
                    {
                        "session_id": sid,
                        "agent_session_id": "agent-replacement",
                        "session_dir": str(other),
                    }
                )
            raise RemoteError("guest unreachable")
        store.delete_session(sid, status=status)

    with (
        patch("nika.remote.workflows.remote_rebind_session", side_effect=_fake_rebind),
        patch("nika.remote.client.RemoteClient") as client,
        patch(
            "nika.execution.session_close.close_session", side_effect=_fake_close
        ) as close_mock,
    ):
        client.return_value.symptom.side_effect = error
        from nika.firecracker.vmm import VmmError

        with pytest.raises(
            VmmError if isinstance(error, RemoteTimeoutError) else RemoteError
        ) as raised:
            lab.attach(session_id=sid, session_dir=str(mirror_dir))

    close_mock.assert_called_once_with(session_id=sid, undeploy=False, status="error")
    if replaced:
        assert store.get_session(sid)["agent_session_id"] == "agent-replacement"
        assert "Could not remove restored session mirror" in "\n".join(
            getattr(raised.value, "__notes__", ())
        )
        store.delete_session(sid, status="finished")
    else:
        assert not store.is_running(sid)


def test_interrupted_pid_publication_terminates_and_reaps_child(
    tmp_path, monkeypatch
) -> None:
    """Interrupted PID publication terminates and reaps spawned Firecracker and uffd children."""
    import subprocess
    import sys

    from nika.firecracker import trial, vmm

    spawned, real_popen = [], subprocess.Popen

    def _spawn(*args, **kwargs):
        proc = real_popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs.get("stdout", subprocess.DEVNULL),
            stderr=kwargs.get("stderr", subprocess.DEVNULL),
            cwd=kwargs.get("cwd"),
            start_new_session=True,
        )
        spawned.append(proc)
        return proc

    def _interrupt(*args, **kwargs):
        raise KeyboardInterrupt("interrupted during PID write")

    monkeypatch.setattr(vmm.subprocess, "Popen", _spawn)
    monkeypatch.setattr(vmm, "write_pid_file", _interrupt)
    vm = vmm.Firecracker(tmp_path / "vm", sys.executable)
    with pytest.raises(KeyboardInterrupt):
        vm.start()
    assert (
        len(spawned) == 1 and spawned[0].poll() is not None and not vm.pid_file.exists()
    )

    monkeypatch.setattr(trial.subprocess, "Popen", _spawn)
    monkeypatch.setattr(trial, "write_pid_file", _interrupt)
    uffd_dir = tmp_path / "uffd"
    uffd_dir.mkdir()
    with pytest.raises(KeyboardInterrupt):
        trial._start_page_server(uffd_dir, uffd_dir / "uffd.sock", uffd_dir / "mem.bin")
    assert len(spawned) == 2 and spawned[1].poll() is not None
    assert not (uffd_dir / "uffd.pid").exists()


def test_kill_pid_file_ignores_sibling_prefix_and_kills_owned_child(tmp_path) -> None:
    """A stale PID pointing to a sibling directory sharing a prefix must never be killed."""
    import subprocess
    import sys

    from nika.firecracker import vmm

    vm_dir, sibling_dir = tmp_path / "vm", tmp_path / "vm-2"
    vm_dir.mkdir()
    sibling_dir.mkdir()
    cmd = [
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        "nika.firecracker.uffd",
        str(sibling_dir / "uffd.sock"),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=sibling_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # Legacy plain-integer PID file in vm/ must not kill process in vm-2/.
        (vm_dir / "uffd.pid").write_text(str(proc.pid), encoding="utf-8")
        assert vmm.kill_pid_file(vm_dir / "uffd.pid") == "gone"
        assert proc.poll() is None

        # JSON PID file for vm/ must not kill process in vm-2/.
        vmm.write_pid_file(
            vm_dir / "firecracker.pid", proc, executable=sys.executable, run_dir=vm_dir
        )
        assert vmm.kill_pid_file(vm_dir / "firecracker.pid") == "uncertain"
        assert proc.poll() is None

        # Mismatched process_start must not kill even in the same directory.
        stale = {
            "pid": proc.pid,
            "process_start": "0",
            "executable": sys.executable,
            "run_dir": str(sibling_dir),
        }
        (sibling_dir / "firecracker.pid").write_text(
            json.dumps(stale), encoding="utf-8"
        )
        assert vmm.kill_pid_file(sibling_dir / "firecracker.pid") == "gone"
        assert proc.poll() is None

        # Matching JSON PID file for sibling_dir kills and reaps the process.
        vmm.write_pid_file(
            sibling_dir / "uffd.pid",
            proc,
            executable=sys.executable,
            run_dir=sibling_dir,
        )
        vmm.kill_pid_file(sibling_dir / "uffd.pid")
        assert proc.poll() is not None
    finally:
        vmm.terminate_and_reap(proc, force=True)


def test_host_proxy_idle_shutdown_and_partial_request_handling(tmp_path) -> None:
    """HostProxy joins its accept thread on close, bounds stalled header reads, and closes owned clients."""
    import socket
    import time

    from nika.firecracker.vmm import VSOCK, HostProxy, unix_path

    # 1. Idle shutdown wakes accept thread, joins it, and unlinks the Unix socket.
    idle_dir = tmp_path / "idle"
    idle_dir.mkdir()
    idle_proxy = HostProxy(idle_dir, 3128, header_timeout=0.5)
    assert (
        idle_dir / f"{VSOCK}_3128"
    ).exists() and idle_proxy._accept_thread.is_alive()
    idle_proxy.close(timeout=2.0)
    assert (
        not idle_proxy._accept_thread.is_alive()
        and not (idle_dir / f"{VSOCK}_3128").exists()
    )

    # 2. Partial/stalled HTTP request hits header timeout and closes cleanly.
    timeout_dir = tmp_path / "timeout"
    timeout_dir.mkdir()
    timeout_proxy = HostProxy(timeout_dir, 3129, header_timeout=0.15)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            with unix_path(timeout_dir / f"{VSOCK}_3129") as name:
                client.connect(name)
            client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n")
            client.settimeout(2.0)
            assert client.recv(64) == b""
    finally:
        timeout_proxy.close(timeout=2.0)
    assert not timeout_proxy._accept_thread.is_alive()

    # 3. close() interrupts an actively stalled client and joins threads cleanly.
    close_dir = tmp_path / "close"
    close_dir.mkdir()
    closing_proxy = HostProxy(close_dir, 3130, header_timeout=30.0)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        with unix_path(close_dir / f"{VSOCK}_3130") as name:
            client.connect(name)
        client.sendall(b"GET http://example.com/ HTTP/1.1\r\n")
        deadline = time.monotonic() + 2.0
        while not closing_proxy._sockets and time.monotonic() < deadline:
            time.sleep(0.01)
        assert closing_proxy._sockets
        closing_proxy.close(timeout=2.0)
        assert (
            not closing_proxy._accept_thread.is_alive() and not closing_proxy._sockets
        )
        client.settimeout(1.0)
        try:
            assert client.recv(64) == b""
        except OSError:
            pass
