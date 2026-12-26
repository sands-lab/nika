"""Regression checks for temporary resources owned by controllers and builders."""

import os
import shlex
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("failure", ["stub", "stream", "thread"])
def test_setup_failure_stops_requests_and_closes_channel(monkeypatch, failure):
    from nika.net_env.utils.kathara import p4rt_client as client

    grpc = Mock()
    v1 = Mock()
    monkeypatch.setitem(sys.modules, "grpc", grpc)
    monkeypatch.setitem(sys.modules, "p4.v1", v1)
    channel = grpc.insecure_channel.return_value
    stub = v1.p4runtime_pb2_grpc.P4RuntimeStub
    stream = stub.return_value.StreamChannel
    thread = Mock()
    monkeypatch.setattr(client.threading, "Thread", thread)
    request_queue = client.queue.Queue()
    monkeypatch.setattr(client.queue, "Queue", lambda: request_queue)
    steps = {"stub": stub, "stream": stream, "thread": thread}
    steps[failure].side_effect = RuntimeError(failure)

    with pytest.raises(RuntimeError, match=failure):
        client.SwitchClient("switch:9559", 1)
    channel.close.assert_called_once_with()
    assert request_queue.get_nowait() is None


def test_arbitration_failure_closes_stream_and_channel(monkeypatch):
    p4runtime_pb2 = pytest.importorskip("p4.v1.p4runtime_pb2")
    import grpc
    from p4.v1 import p4runtime_pb2_grpc

    from nika.net_env.utils.kathara import p4rt_client as client

    # Bound request iteration even if the close sentinel regresses.
    request_queue = client.queue.Queue()
    monkeypatch.setattr(client.queue, "Queue", lambda: request_queue)
    channel = Mock()
    stub = Mock()
    rejection = p4runtime_pb2.StreamMessageResponse()
    rejection.arbitration.status.code = 7
    stub.StreamChannel.return_value = iter([rejection])
    monkeypatch.setattr(grpc, "insecure_channel", Mock(return_value=channel))
    monkeypatch.setattr(p4runtime_pb2_grpc, "P4RuntimeStub", Mock(return_value=stub))
    with pytest.raises(RuntimeError, match="arbitration lost"):
        client.SwitchClient("switch:9559", 1)
    channel.close.assert_called_once_with()
    assert request_queue.get_nowait().arbitration.device_id == 1
    assert request_queue.get_nowait() is None


@pytest.mark.parametrize("failure", ["source", "compile", "json", "p4info", None])
def test_pipeline_staging_ownership(monkeypatch, tmp_path, failure):
    from nika.failures.support import p4_runtime
    from nika.net_env.utils.kathara import p4_fabric

    source = tmp_path / "source.p4"
    source.write_bytes(b"program")
    files = {"switch": set(), "fabric_mgr": set()}

    def copy_in(runtime, host, dest, data):
        files[host].add(dest)
        step = (
            "source"
            if host == "switch"
            else "json"
            if dest.endswith(".json")
            else "p4info"
        )
        if step == failure:
            raise RuntimeError(step)

    def compile_on_switch(runtime, host, program, info, device):
        files[host].update([program + "i", f"/tmp/{info}", f"/tmp/{device}"])
        if failure == "compile":
            raise RuntimeError("compile")

    def remove(host, command):
        args = shlex.split(command)
        assert args[:2] == ["rm", "-f"]
        files[host].difference_update(args[2:])

    runtime = Mock()
    runtime.exec.side_effect = remove
    monkeypatch.setattr(p4_fabric, "copy_into_switch", copy_in)
    monkeypatch.setattr(p4_fabric, "copy_from_switch", Mock(return_value=b"compiled"))
    monkeypatch.setattr(p4_fabric, "compile_pipeline_on_switch", compile_on_switch)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            p4_runtime.load_blackhole_pipeline(runtime, "switch", source)
    else:
        info, device = p4_runtime.load_blackhole_pipeline(runtime, "switch", source)
        assert files["fabric_mgr"] == {info, device}
        assert not files["switch"]
        p4_runtime.remove_staged_pipeline(runtime, info, device)
    assert not any(files.values())


@pytest.mark.parametrize("fail_replace", [False, True])
def test_kubeconfig_private_atomic_publish(monkeypatch, tmp_path, fail_replace):
    from nika.net_env.utils.kathara import kubeconfig_export

    target = tmp_path / "kubeconfig.yaml"
    target.write_text("previous")
    target.chmod(0o644)
    metadata = {}
    replace = os.replace

    def retrieve(machine, remote, directory):
        assert Path(directory).parent == tmp_path
        (Path(directory) / Path(remote).name).write_text(
            "server: https://127.0.0.1:6443"
        )

    def publish(staged, dest):
        assert Path(staged).parent == tmp_path
        assert dest == target and target.read_text() == "previous"
        assert stat.S_IMODE(Path(staged).stat().st_mode) == 0o600
        if fail_replace:
            raise OSError("publish failed")
        replace(staged, dest)

    module = MagicMock()
    module.Kathara.get_instance.return_value.retrieve_files.side_effect = retrieve
    monkeypatch.setitem(sys.modules, "Kathara.manager.Kathara", module)
    monkeypatch.setattr(os, "replace", publish)

    def export():
        return kubeconfig_export.write_host_kubeconfig(
            controller_machine=object(),
            remote_kubeconfig_path="/etc/k3s.yaml",
            runtime_workdir=tmp_path,
            port=8123,
            metadata=metadata,
        )

    if fail_replace:
        with pytest.raises(OSError, match="publish failed"):
            export()
        assert target.read_text() == "previous"
        assert not metadata
    else:
        assert export() == target
        assert target.read_text() == "server: https://localhost:8123"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert metadata == {"kubeconfig_path": str(target), "k8s_controller_port": 8123}
    assert list(tmp_path.iterdir()) == [target]


def test_firecracker_build_key_tracks_recipe_and_patch(monkeypatch, tmp_path):
    from nika.firecracker import binary

    patch = tmp_path / "fix.patch"
    patch.write_bytes(b"original")
    monkeypatch.setattr(binary, "PATCH", patch)
    key = binary.build_key()
    assert key == binary.build_key()
    monkeypatch.setattr(binary, "BUILD", binary.BUILD + "\necho changed")
    changed = binary.build_key()
    assert changed != key
    patch.write_bytes(b"updated")
    assert binary.build_key() != changed


@pytest.mark.parametrize("action", ["image", "caches", "checkout"])
def test_firecracker_archive_removed_after_failure(monkeypatch, tmp_path, action):
    from nika.firecracker import base

    cache = tmp_path / "new" / "cache"
    monkeypatch.setattr(base, "cache_dir", lambda: cache)
    monkeypatch.setattr(base, "_docker", Mock())
    monkeypatch.setattr(base, "_repo_files", Mock(return_value=["README.md"]))

    def fail_archive(cmd, **kwargs):
        if cmd[0] == "tar" or cmd[:2] == ["docker", "save"]:
            archive = Path(cmd[cmd.index("-cf" if cmd[0] == "tar" else "-o") + 1])
            assert archive.parent == cache and archive.is_file()
            raise OSError("archive failed")

    monkeypatch.setattr(base.subprocess, "run", fail_archive)
    with pytest.raises(OSError, match="archive failed"):
        if action == "image":
            base._load_image(tmp_path, "image")
        elif action == "caches":
            (cache / "helm").mkdir(parents=True)
            base._copy_caches(tmp_path)
        else:
            base._build_rootfs(tmp_path)
    assert not list(cache.glob("*.tar"))
