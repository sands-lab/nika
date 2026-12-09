"""Unit tests for nika.firecracker settings, routing and naming (no VM needed)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from nika.remote.config import (
    RemoteConfig,
    is_remote_enabled,
    load_remote_config,
    remote_override,
)
from nika.run_config.loader import reset_run_config, set_run_config
from nika.run_config.schema import RunConfig, FirecrackerSettings
from nika.firecracker import image

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("saved", ["lab", "injected", "timed"])
@pytest.mark.parametrize("verify", [False, True])
def test_restore_runs_one_health_or_case_check(saved, verify):
    from types import SimpleNamespace
    from nika.firecracker.trial import TrialLab

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"verify_after_restore": verify}}}}
        )
    )
    injected = saved == "injected"
    lab = TrialLab({}, trial_key="owned", owner="test")
    lab.image = SimpleNamespace(session_id="image", key="healthy")
    if saved != "lab":
        # A timed task's case image is healthy: its schedule runs after restore.
        lab.case = SimpleNamespace(
            session_id="case-session",
            key="case",
            has_symptom_baseline=True,
            injected=injected,
        )
    with (
        patch(
            "nika.remote.workflows.remote_rebind_session", return_value="trial"
        ) as rebind,
        patch("nika.remote.workflows._client") as client,
        patch("nika.firecracker.trial._record_trial_timings"),
    ):
        client.return_value.symptom.return_value = {"ok": True}
        client.return_value.verify_session.return_value = {
            "ready": True,
            "verified": False,
        }
        assert lab.attach(session_id="trial") == "trial"
    assert rebind.call_args.kwargs["restore_runtime"] is True
    assert rebind.call_args.args[0] == ("image" if saved == "lab" else "case-session")
    assert client.return_value.symptom.call_count == int(injected)
    assert client.return_value.verify_session.call_count == int(verify and not injected)
    if injected:
        assert (
            client.return_value.symptom.call_args.kwargs["baseline_session"]
            == "case-session"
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
        patch("nika.remote.workflows._client") as client,
        patch("nika.workflows.session.close.close_session") as close,
    ):
        symptom = client.return_value.symptom
        symptom.return_value = {"ok": False, "payload": {"error": "no expired TLS"}}
        with pytest.raises(trial.VmmError, match="within 3s.*no expired TLS"):
            lab.attach(session_id="trial")
        assert [call.kwargs["timeout"] for call in symptom.call_args_list] == [3, 1]
    close.assert_called_once_with(session_id="trial", undeploy=False, status="error")


def test_multi_fault_rows_use_case_images():
    from nika.firecracker.case import wants_case_image

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"execution": {"firecracker": {"case_images": True}}}}
        )
    )
    assert wants_case_image({"problem": "link_down+tls_certificate_expired"})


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
        "problem": "link_down",
        "traffic": {"pattern": "incast"},
        "schedule": {
            "agent_start": 0,
            "events": [
                {"traffic": "business", "at": 10},
                {"traffic": "background", "at": 20},
                {
                    "problem": "link_down",
                    "inject": {"host_name": "client_0", "intf_name": "eth0"},
                    "at": 30,
                },
            ],
        },
    }
    # The timed task's case image saves the healthy network and baselines.
    assert wants_case_image(row)
    params = image.variant_for_row(row)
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


@pytest.fixture(autouse=True)
def _clean_run_config():
    reset_run_config()
    yield
    reset_run_config()


def test_restored_vm_preserves_guest_clock_before_lab_exposure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nika.firecracker import trial

    lab = object.__new__(trial.TrialLab)
    lab.image = SimpleNamespace(key="healthy", path=tmp_path / "image")
    lab.case = None
    lab.dir = tmp_path / "restored"
    lab.trial_key = "clock-test"
    lab.owner = "clock-test"
    lab.timings = {}
    lab.sandbox_backend = None
    calls = []

    def reject_clock_change(*args, **kwargs):
        raise AssertionError("Restore must preserve the snapshot's guest clock")

    def expose(backend):
        assert calls == ["ready"]
        raise RuntimeError("Lab exposure reached")

    monkeypatch.setattr(
        trial, "firecracker_settings", lambda: SimpleNamespace(huge_pages=False)
    )
    clone = MagicMock()
    monkeypatch.setattr(trial, "_clone", clone)
    monkeypatch.setattr(trial, "firecracker_binary", lambda: "firecracker")
    monkeypatch.setattr(trial, "Firecracker", MagicMock())
    monkeypatch.setattr(
        trial, "wait_http_ok", lambda *args, **kw: calls.append("ready")
    )
    monkeypatch.setattr(trial, "guest_exec", reject_clock_change, raising=False)
    monkeypatch.setattr(trial, "gateway_route", expose)
    with pytest.raises(RuntimeError, match="Lab exposure reached"):
        lab._restore()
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
    # Large P4 gateway labs otherwise lose BMv2 processes to the guest OOM killer.
    assert image.vm_memory_mib({"scenario": "p4_dc_gateway", "topo_size": "l"}) == 8192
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
    assert image.vm_memory_mib({"scenario": "dc_clos"}) == 8 * 1024
    # 1 guest vCPU + 11 x 250 millicores -> 4; SR Linux 11 x 1 vCPU -> 12.
    assert image.vm_cpus(sonic) == 4
    assert image.vm_cpus(srl) == 12
    assert image.vm_cpus({"scenario": "dc_clos"}) == 4
    dc_clos_sonic = {
        "scenario": "dc_clos",
        "backend": "containerlab",
        "device_profile": "sonic",
    }
    dc_clos_srl = {
        "scenario": "dc_clos",
        "backend": "containerlab",
        "device_profile": "nokia_srlinux",
    }
    # Six routers plus twelve endpoints use each platform's resource formula.
    assert image._platform_nodes(json.dumps(dc_clos_sonic, sort_keys=True)) == (6, 12)
    assert image._platform_nodes(json.dumps(dc_clos_srl, sort_keys=True)) == (6, 12)
    assert image.vm_memory_mib(dc_clos_sonic) == 8 * 1024
    assert image.vm_memory_mib(dc_clos_srl) == 12 * 1024
    assert image.vm_cpus(dc_clos_sonic) == 4
    assert image.vm_cpus(dc_clos_srl) == 7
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
    from nika.telemetry import TELEMETRY_KINDS, apply_telemetry

    params = {"scenario": scenario, "device_profile": profile, "backend": "kathara"}
    if scenario.startswith("isp_"):
        params.update(igp="ospf", bgp_mode="ebgp")
    else:
        params["topo_size"] = "s"
    env = get_net_env_instance(
        scenario, **{key: value for key, value in params.items() if key != "scenario"}
    )
    apply_telemetry(env, TELEMETRY_KINDS)
    params = image.variant(**params)
    set_run_config(RunConfig())
    usable = (image.vm_memory_mib(params) - image.GUEST_BASE_MIB) * 2**20
    assert usable >= env.native_lab_memory()
    assert image.vm_memory_mib(params) * 2**20 - env.native_lab_memory() >= 2 * 1024**3


@pytest.mark.parametrize("telemetry", [None, [], ["syslog", "prometheus", "syslog"]])
def test_lab_image_deployment_keeps_task_telemetry(telemetry):
    from nika.remote.protocol import EnvStartRequest
    from nika.telemetry import TELEMETRY_KINDS

    row = {"scenario": "campus_lan", "topo_size": "s"}
    if telemetry is not None:
        row["telemetry"] = telemetry
    request = EnvStartRequest(**image.variant_for_row(row))
    assert request.telemetry == sorted(
        TELEMETRY_KINDS if telemetry is None else set(telemetry)
    )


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
    session = MagicMock(session_id="s1", session_dir="/tmp/s1")
    with (
        patch.object(workflows, "_client", return_value=client),
        patch.object(workflows, "Session", return_value=session),
        patch.object(workflows, "_pull_and_fix_local"),
    ):
        session.load_running_session.return_value = session
        workflows.remote_close_session("s1", undeploy=True)
    client.close_session.assert_called_once_with("s1", undeploy=False, stop_all=False)


def test_image_key_tracks_variant_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from nika.telemetry import TELEMETRY_KINDS

    set_run_config(RunConfig())
    params = image.variant(scenario="dc_clos", topo_size="s", igp=None)
    assert params == {
        "scenario": "dc_clos",
        "topo_size": "s",
        "telemetry": sorted(TELEMETRY_KINDS),
    }
    monkeypatch.setattr(image, "base_manifest", lambda: {"id": "base-1"})
    monkeypatch.setattr(image, "code_fingerprint", lambda: "a")
    monkeypatch.setattr(image, "firecracker_binary", lambda: "/fc")
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-1")
    key = image.image_key(params)
    assert key == image.image_key(dict(params))
    assert key != image.image_key({**params, "topo_size": "m"})
    assert key != image.image_key({**params, "telemetry": []})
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


@pytest.mark.parametrize(
    "telemetry", [None, [], ["pingmesh"], ["netflow", "prometheus", "syslog"]]
)
def test_image_deployment_keeps_native_telemetry_semantics(telemetry, monkeypatch):
    from nika.remote.protocol import EnvStartRequest
    from nika.telemetry import TELEMETRY_KINDS, normalize_telemetry

    row = {"scenario": "campus_lan", "topo_size": "s", "telemetry": telemetry}
    params = image.variant_for_row(row)
    request = EnvStartRequest(**params)
    expected = normalize_telemetry(TELEMETRY_KINDS if telemetry is None else telemetry)
    assert request.telemetry == list(expected)
    assert EnvStartRequest(scenario="campus_lan").telemetry is None
    assert (
        normalize_telemetry(
            TELEMETRY_KINDS if request.telemetry is None else request.telemetry
        )
        == expected
    )
    monkeypatch.setattr(image, "base_manifest", lambda: {"id": "base-1"})
    monkeypatch.setattr(image, "code_fingerprint", lambda: "a")
    monkeypatch.setattr(image, "firecracker_binary", lambda: "/fc")
    monkeypatch.setattr(image, "binary_id", lambda path: "fc-1")
    other = image.variant_for_row({**row, "telemetry": ["pingmesh", "prometheus"]})
    assert image.image_key(params) != image.image_key(other)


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


def test_gateway_route_follows_the_sandbox_runtime() -> None:
    from nika.firecracker.trial import gateway_route

    # Host agents and E2B tunnels dial the forwarder on this host's loopback.
    assert gateway_route(None) == ("127.0.0.1", None)
    assert gateway_route("e2b") == ("127.0.0.1", None)
    # Docker Sandboxes reach this host through their bridge name.
    assert gateway_route("sbx") == ("0.0.0.0", "host.docker.internal")


def test_guest_exec_frames_stdin_and_reports_status(tmp_path) -> None:
    """The host side of nika-guest-exec: vsock handshake, sized stdin, exit status."""
    import base64
    import socket
    import threading

    from nika.firecracker import vmm

    uds = tmp_path / "vsock.sock"
    server = socket.socket(socket.AF_UNIX)
    from nika.firecracker.vmm import unix_path

    with unix_path(uds) as name:
        server.bind(name)
    server.listen(2)

    def fake_guest() -> None:
        for _ in range(2):
            conn, _ = server.accept()
            stream = conn.makefile("rb")
            assert stream.readline() == f"CONNECT {vmm.EXEC_PORT}\n".encode()
            conn.sendall(b"OK 1\n")
            script = base64.b64decode(stream.readline()).decode()
            data = stream.read(int(stream.readline()))
            status = 0 if script == "cat" else 3
            # A background job may still print after the status line.
            conn.sendall(data + f"\n__nika_exit={status}\nlate output\n".encode())
            conn.shutdown(socket.SHUT_RDWR)  # the makefile() keeps the socket open
            conn.close()

    threading.Thread(target=fake_guest, daemon=True).start()
    assert vmm.guest_exec(uds, "cat", stdin=b"payload") == "payload"
    with pytest.raises(vmm.VmmError, match="failed \\(3\\)"):
        vmm.guest_exec(uds, "false")


def test_page_server_prefetches_only_data_extents(tmp_path) -> None:
    """Holes in a sparse lab image memory file are not copied into the guest."""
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


def test_scheduler_groups_trials_by_variant() -> None:
    from types import SimpleNamespace

    from nika.firecracker.schedule import group_by_variant

    set_run_config(RunConfig())
    rows = [
        {"scenario": "dc_clos", "topo_size": "s", "problem": "a"},
        {"scenario": "campus_lan", "topo_size": "s", "problem": "b"},
        {"scenario": "dc_clos", "topo_size": "s", "problem": "c"},
        {"scenario": "dc_clos", "topo_size": "m", "problem": "d"},
    ]
    ordered = group_by_variant([SimpleNamespace(row=r) for r in rows])
    assert [t.row["problem"] for t in ordered] == ["a", "c", "b", "d"]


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
    # Nodes and declared infrastructure budgets exceed the configured floor.
    assert schedule.hugepage_need_mib(row) == 5 * 1024
    assert schedule.hugepage_need_mib({"scenario": "k8s_lab"}) == 8192


def test_firecracker_runs_have_no_heavy_tier() -> None:
    from types import SimpleNamespace

    from nika.workflows.benchmark.admit import CLASS_LIGHT, resource_class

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
    assert memdiff.read_index(diff) == [0, 1, memdiff.BLOCK // page + 5]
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
        "problem": "link_down",
        "inject": {"host_name": "leaf_1"},
        "root_causes": [{"resource": {"kind": "node", "node": "leaf_1"}}],
    }
    key = case.case_key(row)
    assert key == case.case_key(dict(row))
    assert key != case.case_key({**row, "inject": {"host_name": "leaf_2"}})
    monkeypatch.setattr(case, "image_key", lambda params: "img-2")
    assert key != case.case_key(row)  # a new lab image needs new case images
    assert case.wants_case_image(row)
    assert not case.wants_case_image({**row, "problem": "healthy"})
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


def test_unix_sockets_work_in_deep_vm_directories(tmp_path) -> None:
    import socket

    from nika.firecracker.vmm import unix_path

    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    path = deep / "vsock.sock_8700"
    assert len(str(path)) > 108
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with unix_path(path) as name:
        server.bind(name)
    server.listen(1)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with unix_path(path) as name:
        client.connect(name)
    server.accept()[0].close()
    client.close()
    server.close()
    assert path.exists()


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
    # An image written before the injected flag existed carries its injection.
    assert case._ready_case("case1").injected is True
    (kept / "case.json").write_text(
        json.dumps(
            {
                "image": "lab1",
                "image_created": 1.0,
                "session_id": "c",
                "injected": False,
            }
        )
    )
    assert case._ready_case("case1").injected is False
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
    assert base._host_plugins() == ["kathara/katharanp_vde:amd64"]
    monkeypatch.setattr(
        base.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="kathara/katharanp_vde:pinned true\n"),
    )
    assert base._host_plugins() == ["kathara/katharanp_vde:pinned"]


def test_trial_disk_writes_do_not_change_image_or_next_trial(tmp_path):
    source = tmp_path / "image.ext4"
    first, second = tmp_path / "trial1.ext4", tmp_path / "trial2.ext4"
    source.write_bytes(b"default device configuration\n")
    try:
        image._clone(source, first)
    except RuntimeError as exc:
        if "Operation not supported" in str(exc):
            pytest.skip("Requires a filesystem with reflink support")
        raise
    first.write_bytes(b"agent-selected flows and device configuration\n")
    image._clone(source, second)
    assert (
        source.read_bytes() == second.read_bytes() == b"default device configuration\n"
    )


def test_uffd_guest_stays_paused_until_prefetch_is_ready(tmp_path):
    import threading
    from unittest.mock import Mock
    from nika.firecracker.trial import _wait_prefetch

    ready = tmp_path / "uffd.ready"
    started, finished = threading.Event(), threading.Event()
    server = Mock()
    server.poll.return_value = None

    def wait():
        started.set()
        _wait_prefetch(server, ready, timeout=2)
        finished.set()

    worker = threading.Thread(target=wait)
    worker.start()
    assert started.wait(1)
    assert not finished.wait(0.03)
    ready.touch()
    assert finished.wait(1)
    worker.join(1)
    assert not worker.is_alive()


def test_failed_prefetch_does_not_resume_a_partial_guest(tmp_path):
    from unittest.mock import Mock
    from nika.firecracker.trial import _wait_prefetch
    from nika.firecracker.vmm import VmmError

    server = Mock()
    server.poll.return_value = 1
    with pytest.raises(VmmError, match="exited before"):
        _wait_prefetch(server, tmp_path / "missing")
    server.poll.return_value = None
    with pytest.raises(VmmError, match="timed out"):
        _wait_prefetch(server, tmp_path / "missing", timeout=0)


def test_only_uffd_snapshot_load_defers_guest_execution(tmp_path):
    from unittest.mock import Mock
    from nika.firecracker.vmm import Firecracker

    vm = Firecracker(tmp_path, "unused")
    vm.api = Mock()
    for uffd, resume in [(tmp_path / "uffd.sock", False), (None, True)]:
        vm.load(state=tmp_path / "vm.state", memory=tmp_path / "mem", uffd_socket=uffd)
        assert vm.api.call_args.args[2]["resume_vm"] is resume


@pytest.mark.parametrize(("size", "cpus"), [("s", 4), ("m", 4), ("l", 8)])
def test_software_dataplane_cpu_minimum_follows_deployed_scale(size, cpus):
    set_run_config(RunConfig())
    params = {"scenario": "p4_dc_gateway", "topo_size": size}
    assert image.vm_cpus(params) == cpus
    configured = RunConfig()
    configured.nika.execution.firecracker.vm_cpus_overrides = {"p4_dc_gateway": 2}
    set_run_config(configured)
    assert image.vm_cpus(params) == 2


def test_base_ebgp_image_deploys_without_an_explicit_rpki_overlay():
    from nika.remote.protocol import EnvStartRequest

    params = image.variant_for_row({"scenario": "isp_abilene", "bgp_mode": "ebgp"})
    request = EnvStartRequest(**params)
    assert request.bgp_mode == "ebgp"
    assert not request.rpki


@pytest.mark.parametrize("timed", [False, True])
def test_case_image_saves_member_baselines_before_injecting(
    tmp_path, monkeypatch, timed
):
    from types import SimpleNamespace

    from nika.firecracker import case

    calls = []
    inject = {
        "link_down[1]": {"host_name": "router_core_1", "intf_name": "eth1"},
        "link_down[2]": {"host_name": "router_core_1", "intf_name": "eth0"},
    }
    row = {
        "scenario": "campus_lan",
        "topo_size": "s",
        "problem": "link_down+link_down",
        "problems": ["link_down", "link_down"],
        "inject": inject,
    }
    if timed:
        row = {
            "scenario": "campus_lan",
            "topo_size": "s",
            "problem": "link_down",
            "problems": ["link_down"],
            "inject": {},
            "schedule": {
                "agent_start": 60,
                "events": [
                    {"problem": "link_down", "inject": params, "at": at}
                    for at, params in zip((0, 30), inject.values())
                ],
            },
        }

    class Lab:
        def __init__(self, *args, **kwargs):
            self.dir = tmp_path / "lab"
            self.image = SimpleNamespace(
                key="img", created=1.0, path=tmp_path / "image"
            )

        def __enter__(self):
            self.dir.mkdir(exist_ok=True)
            (self.dir / "case.state").write_text("state")
            return self

        def __exit__(self, *exc):
            return False

        def attach(self, **kwargs):
            calls.append(("attach", kwargs["session_id"]))

    client = MagicMock()
    client.symptom_baseline.side_effect = lambda sid, task: (
        calls.append(("baseline", task is row)) or {"ok": True}
    )
    monkeypatch.setattr("nika.firecracker.trial.TrialLab", Lab)
    monkeypatch.setattr("nika.remote.workflows._client", lambda: client)
    monkeypatch.setattr(
        "nika.workflows.failure.inject.inject_failure",
        lambda **kwargs: calls.append(("inject", kwargs["param_overrides"])),
    )
    monkeypatch.setattr(
        "nika.utils.session_store.SessionStore",
        lambda: SimpleNamespace(delete_session=lambda *a, **k: None),
    )
    monkeypatch.setattr(case, "variant_for_row", lambda row: {})
    monkeypatch.setattr(case, "fib_verification_enabled", lambda: False)
    monkeypatch.setattr(case, "Firecracker", lambda *args: MagicMock())
    monkeypatch.setattr(case, "firecracker_binary", lambda: "firecracker")
    monkeypatch.setattr(case.memdiff, "encode", lambda *args: {"pages": 1, "bytes": 2})
    monkeypatch.setattr(case, "_clone", lambda *args: None)

    build = tmp_path / "build"
    build.mkdir()
    case._build_case(build, "key", row)
    meta = json.loads((build / case.CASE_META).read_text())
    assert calls[:2] == [("attach", "case-key"), ("baseline", True)]
    if timed:
        assert len(calls) == 2
        assert meta["injected"] is False
    else:
        assert calls[2] == ("inject", inject)
        assert meta["injected"] is True
    assert meta["has_symptom_baseline"] is True
