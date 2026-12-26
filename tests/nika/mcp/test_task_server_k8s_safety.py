"""Submission serialization and bounded cluster access."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from nika.mcp import submission
from nika.mcp.k8s import client
from nika.mcp.servers.common import task_server as task

pytestmark = pytest.mark.unit


@pytest.fixture
def slot(tmp_path, monkeypatch):
    monkeypatch.setattr(task, "get_session_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        task, "_submission_catalog", lambda: (set(), set(), "diagnosis")
    )
    monkeypatch.setattr(task, "_submit_reject_limit", lambda: 3)
    return tmp_path


def test_limit_under_contention(slot):
    with ThreadPoolExecutor(max_workers=6) as pool:
        replies = list(pool.map(lambda _: task.submit(True)[0], range(12)))
    assert sum("final" not in reply for reply in replies) == 2
    assert "final" in task.submit(False)[0]
    assert not (slot / "submission.json").exists()


def test_counter_failures_block_submission(slot, monkeypatch):
    counter = slot / task._REJECT_COUNT_NAME
    counter.write_text("corrupt")
    assert task.submit(False) == ["Submission failed."]
    counter.unlink()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("full")))
    assert task.submit(True) == ["Submission failed."]
    assert not (slot / "submission.json").exists()


def test_publication_retry_and_contention(slot, monkeypatch):
    target = slot / "submission.json"

    def fail_link(staged, dest):
        assert (
            json.loads(Path(staged).read_text(encoding="utf-8"))["is_anomaly"] is False
        )
        assert not target.exists()
        raise OSError("full")

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", fail_link)
        assert task.submit(False) == ["Submission failed."]
    assert not target.exists()
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: task.submit(False), range(6)))
    assert replies.count(["Submission success."]) == 1
    assert json.loads(target.read_text())["diagnosis_report"] == "diagnosis"


def test_bounded_reads_and_rebind(tmp_path, monkeypatch):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(client, "require_session_id", lambda: "s")
    kube = tmp_path / "config"
    kube.write_text("one")
    monkeypatch.setattr(client, "resolve_kubeconfig_path", lambda: kube)
    monkeypatch.setattr(client.config, "load_kube_config", Mock())
    api = Mock()
    monkeypatch.setattr(client.client, "ApiClient", api)
    core = Mock()
    networking = Mock()
    monkeypatch.setattr(client.client, "CoreV1Api", lambda _: core)
    monkeypatch.setattr(client.client, "NetworkingV1Api", lambda _: networking)
    monkeypatch.setattr(client.client, "DiscoveryV1Api", Mock())
    reads = [
        core.list_node,
        core.list_namespaced_event,
        core.list_service_for_all_namespaces,
        networking.list_network_policy_for_all_namespaces,
    ]
    for read in reads:
        read.return_value.items = []
    try:
        first = client.get_client()
        first.list_nodes()
        first.list_events()
        first.list_services(all_namespaces=True)
        first.get_network_policies(all_namespaces=True)
        for read in reads:
            connect, timeout = read.call_args.kwargs["_request_timeout"]
            assert 0 < connect <= timeout <= 60
        updated = tmp_path / "next"
        updated.write_text("two")
        updated.replace(kube)
        second = client.get_client()
        assert first is not second
        api.return_value.close.assert_called_once()
        second.list_nodes()
    finally:
        client.reset_client("s")
    assert api.return_value.close.call_count == 2


def test_catalog_closes_on_error(tmp_path, monkeypatch):
    k8s = Mock()
    k8s.list_services.side_effect = TimeoutError
    monkeypatch.setattr(client, "K8sClient", lambda **kw: k8s)
    monkeypatch.setattr(client, "resolve_kubeconfig_path", lambda row: tmp_path)
    with pytest.raises(TimeoutError):
        submission._live_k8s_objects({})
    k8s.close.assert_called_once()


@pytest.mark.parametrize("failing_target", ["tmp", "counter"])
def test_post_commit_cleanup_failure_still_acknowledges_success(
    slot, monkeypatch, failing_target
):
    target = slot / "submission.json"
    counter = slot / task._REJECT_COUNT_NAME
    counter.write_text("1")
    orig_unlink = os.unlink
    orig_path_unlink = Path.unlink

    if failing_target == "tmp":

        def fail_tmp_unlink(path, *args, **kwargs):
            if str(path).endswith(".tmp"):
                raise OSError("cleanup failed")
            return orig_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", fail_tmp_unlink)
    else:

        def fail_counter_unlink(self, *args, **kwargs):
            if self == counter:
                raise OSError("counter cleanup failed")
            return orig_path_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_counter_unlink)

    assert task.submit(False) == ["Submission success."]
    assert json.loads(target.read_text())["diagnosis_report"] == "diagnosis"
    assert task.submit(False) == [
        "Submission rejected: a canonical submission already exists."
    ]
