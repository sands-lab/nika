"""Benchmark engines that NIKA Remote runs for an agent host (#308)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from nika.benchmark_engine.lab_host import LabHostEngineClient
from nika.benchmark_engine.protocol import EngineError, TrialHandle, TrialStatus
from nika.benchmark_engine.schedule import EngineSessionScheduler
from nika.benchmark_engine.server import create_engine_app
from nika.remote.api import create_remote_app
from nika.remote.client import RemoteClient
from nika.remote.config import ENV_REMOTE_TOKEN, RemoteConfig
from nika.remote.engines import EngineConflictError, EngineHost, agent_results_root
from tests.benchmark.engine_helpers import (
    ENDPOINTS,
    GATEWAY,
    LAB_TOKEN,
    REQUEST,
    TOKEN,
    StubEngine,
    host_engine,
    serve,
)

pytestmark = pytest.mark.unit


class _Engine(StubEngine):
    """Answers with the trial folder the request named."""

    legacy = False  # Engines before separate trial records omit the agent's ID.

    def schedule_operation(self, handle, operation):
        raise NotImplementedError

    def start_trial(self, request):
        super().start_trial(request)
        return TrialHandle(
            session_id=request.session_id,
            trial_dir=request.trial_dir,
            agent_session_id=None if self.legacy else f"agent-{request.session_id}",
        )


def test_lab_host_runs_a_trial_and_returns_its_files(tmp_path, monkeypatch) -> None:
    """Lifecycle calls go through the daemon; the engine's files come back."""
    results, staging = tmp_path / "agent" / "results", tmp_path / "lab" / "staging"
    trial_dir = results / "trials" / "t1"
    engine, host = _Engine(), EngineHost(staging_root=tmp_path / "lab")
    monkeypatch.setenv(ENV_REMOTE_TOKEN, LAB_TOKEN)
    with (
        serve(create_engine_app(engine, token=TOKEN)) as engine_url,
        serve(create_remote_app(engines=host, token=LAB_TOKEN)) as daemon_url,
    ):
        hosted, stopped = host_engine(host, engine_url, results, staging)
        remote = RemoteClient(
            RemoteConfig(
                enabled=True, url=daemon_url, artifact_root="", token=LAB_TOKEN
            )
        )
        client = LabHostEngineClient(remote, "e1", token=TOKEN)

        # Without the lab host's token, nothing reaches the engine.
        request = urllib.request.Request(
            f"{daemon_url}/v1/engines/e1/v1/describe", data=b"{}", method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request, timeout=5)
        assert denied.value.code == 401

        # An earlier attempt of this trial left its files on the lab host.
        remote_trial = staging / "trials" / "t1"
        remote_trial.mkdir(parents=True)
        (remote_trial / "tool_calls.jsonl").write_text('{"attempt": 1}\n')

        handle = client.start_trial(
            REQUEST.model_copy(update={"trial_dir": str(trial_dir)})
        )
        assert hosted.trials == {handle.session_id: str(trial_dir)}
        assert not remote_trial.exists()
        # A scheduled task's observer needs no session record on this host.
        assert EngineSessionScheduler(client, handle).directory == trial_dir

        # The engine wrote these on the lab host; the frontend owns run.json.
        remote_trial.mkdir(parents=True)
        (remote_trial / "submission.json").write_text('{"is_anomaly": true}')
        (remote_trial / "run.json").write_text('{"by": "engine"}')
        trial_dir.mkdir(parents=True)
        (trial_dir / "run.json").write_text('{"by": "frontend"}')

        # The agent dials the gateway at the lab host.
        endpoints = client.agent_endpoints(handle, GATEWAY)
        assert endpoints.agent_url == endpoints.gateway_url == "http://127.0.0.1:9100"
        sent = next(call[2] for call in engine.calls if call[0] == "agent_endpoints")
        assert sent.bind_host == "0.0.0.0" and sent.agent_host == "127.0.0.1"
        assert ENDPOINTS.session_token == endpoints.session_token

        client.close_agent_endpoints(handle)
        assert json.loads((trial_dir / "submission.json").read_text()) == {
            "is_anomaly": True
        }
        assert json.loads((trial_dir / "run.json").read_text()) == {"by": "frontend"}
        assert not (trial_dir / "tool_calls.jsonl").exists()

        client.stop_trial(handle)
        assert hosted.trials == {}
        assert not stopped

        # A trial that failed before the engine wrote any file stops cleanly.
        early = REQUEST.model_copy(
            update={"session_id": "t2", "trial_dir": str(results / "trials" / "t2")}
        )
        client.stop_trial(client.start_trial(early))
        assert hosted.trials == {}

        # An earlier run's engine still has this trial open: its files stay.
        old, _ = host_engine(host, engine_url, results, staging, engine_id="e0")
        busy = str(results / "trials" / "t4")
        old.trials["old-t4"] = busy
        (staging / "trials" / "t4").mkdir(parents=True)
        (staging / "trials" / "t4" / "submission.json").write_text("{}")
        with pytest.raises(EngineError, match="still belongs to an open trial"):
            client.start_trial(
                REQUEST.model_copy(update={"session_id": "t4", "trial_dir": busy})
            )
        assert (staging / "trials" / "t4" / "submission.json").exists()
        assert "t4" not in hosted.trials
        del host._engines["e0"]

        # An engine that keeps the agent's ID to itself cannot serve this host.
        engine.legacy = True
        legacy = REQUEST.model_copy(
            update={"session_id": "t3", "trial_dir": str(results / "trials" / "t3")}
        )
        with pytest.raises(EngineError, match="agent session ID"):
            client.start_trial(legacy)
        assert hosted.trials == {}


@pytest.mark.parametrize("shutdown_first", [False, True])
def test_expired_lease_aborts_open_trials(
    tmp_path, monkeypatch, shutdown_first
) -> None:
    """A gone agent host leaves no environment behind on the lab host."""
    results = tmp_path / "agent" / "results"
    engine, host = _Engine(), EngineHost(staging_root=tmp_path / "lab")
    monkeypatch.setenv(ENV_REMOTE_TOKEN, LAB_TOKEN)
    with (
        serve(create_engine_app(engine, token=TOKEN)) as engine_url,
        serve(create_remote_app(engines=host, token=LAB_TOKEN)) as daemon_url,
    ):
        hosted, stopped = host_engine(host, engine_url, results, tmp_path / "s")
        remote = RemoteClient(
            RemoteConfig(
                enabled=True, url=daemon_url, artifact_root="", token=LAB_TOKEN
            )
        )
        client = LabHostEngineClient(remote, "e1", token=TOKEN)
        trial_dir = str(results / "trials" / "t1")
        client.start_trial(REQUEST.model_copy(update={"trial_dir": trial_dir}))

        assert host.sweep(now=time.monotonic()) == []  # Lease still valid.
        # Pause between lease selection and the worker starting.
        workers = []
        with monkeypatch.context() as patch:
            patch.setattr(
                "threading.Thread.start", lambda worker: workers.append(worker)
            )
            assert host.sweep(now=time.monotonic() + host.lease_sec + 1) == ["e1"]
        if shutdown_first:
            host.stop_all()
            assert stopped == [True]
        (worker,) = workers
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert stopped == [True]
        aborted = [call for call in engine.calls if call[0] == "stop_trial"]
        assert [(call[1].trial_dir, call[2]) for call in aborted] == [
            (trial_dir, "aborted")
        ]


@pytest.mark.parametrize("raw", ["results", "/", "/etc/nika", "/a/../etc", "/opt/nika"])
def test_results_root_must_not_shadow_engine_folders(raw: str) -> None:
    with pytest.raises(ValueError):
        agent_results_root(raw)


def test_trial_files_stay_inside_the_run(tmp_path) -> None:
    hosted, _ = host_engine(
        EngineHost(staging_root=tmp_path), "http://x", Path("/srv/results"), tmp_path
    )
    assert hosted.local_path("/srv/results/trials/t1") == tmp_path / "trials" / "t1"
    for outside in ("/srv/other/t1", "/srv/results/../other"):
        with pytest.raises(ValueError):
            hosted.local_path(outside)


def test_settlement_conflict_and_delayed_completion(tmp_path, monkeypatch):
    import io
    from email.message import Message
    from unittest.mock import Mock

    from nika.benchmark_engine.client import EngineClient

    host = EngineHost(staging_root=tmp_path)
    hosted, _ = host_engine(host, "http://unused", tmp_path, tmp_path / "staged")
    directory = str(tmp_path / "trial")
    req = REQUEST.model_copy(update={"trial_dir": directory})
    body = json.dumps({"request": req.model_dump()}).encode()
    sid = req.session_id
    assert host._track(hosted, body) is None
    old = host._reservation(hosted, sid)
    stopped = json.dumps(
        {
            "result": {
                "state": "stopped",
                "session_id": sid,
                "handle": {"agent_session_id": "a"},
            }
        }
    ).encode()

    def conflict(*args, **kwargs):
        status, raw = host.forward("e1", "v1/start_trial", body, TOKEN)
        assert status == 409
        raise urllib.error.HTTPError(
            "http://unused", status, "conflict", Message(), io.BytesIO(raw)
        )

    client = EngineClient("http://unused", token=TOKEN)
    abandon = Mock()
    monkeypatch.setattr(client, "_abandon", abandon)
    monkeypatch.setattr(urllib.request, "urlopen", conflict)

    def fail(*args):
        with pytest.raises(FileExistsError):
            client.start_trial(req)
        abandon.assert_not_called()
        raise OSError("snapshot full")

    snapshot = host._snapshot_final_dir
    monkeypatch.setattr(host, "_snapshot_final_dir", fail)
    with pytest.raises(OSError):
        host._settle(hosted, stopped, old)
    assert host._reservation(hosted, sid) is old and host._track(hosted, body)
    monkeypatch.setattr(host, "_snapshot_final_dir", snapshot)
    live = hosted.local_path(directory)
    live.mkdir(parents=True)
    (live / "answer").write_text("old")
    host._settle(hosted, stopped, old)
    assert host._track(hosted, body) is None
    host._settle(hosted, stopped, old)
    assert sid in hosted.trials
    assert (
        host.read_trial(
            "e1", directory, "a", lambda path: (path / "answer").read_text()
        )
        == "old"
    )


def test_failed_shutdown_is_quarantined_and_retried_by_id(tmp_path, monkeypatch):
    from unittest.mock import Mock

    host = EngineHost(staging_root=tmp_path)
    first, _ = host_engine(host, "http://unused", tmp_path, tmp_path / "a")
    _, closed = host_engine(host, "http://unused", tmp_path, tmp_path / "b", "e2")
    first.stack.callback(Mock(side_effect=OSError("Docker offline")))
    first.trials["case"] = str(tmp_path / "trial")
    client = Mock()
    handle = TrialHandle(
        session_id="case", trial_dir=first.trials["case"], agent_session_id="agent"
    )
    client._status.return_value = TrialStatus(
        session_id=handle.session_id, state="deployed", handle=handle
    )
    monkeypatch.setattr(first, "client", lambda: client)
    with pytest.raises(ExceptionGroup):
        host.stop_all()
    client.stop_engine_trial.assert_called_once_with(handle, status="aborted")
    assert closed and host._draining == {"e1": first} and host._reserved_trials
    retry = Mock(side_effect=[OSError("still live"), None])
    monkeypatch.setattr("nika.remote.engines.remove_engine_container", retry)
    with pytest.raises(OSError):
        host.stop("e1")
    assert host._reserved_trials
    host.stop("e1")
    assert retry.call_args.args == ("engine-id",)
    assert not host._draining and not host._reserved_trials


def test_late_archive_never_writes_replacement(tmp_path, monkeypatch):
    from nika.remote.artifacts import pack_session_dir

    folder = tmp_path / "trial"
    folder.mkdir()
    data = tmp_path / "old"
    data.mkdir()
    for name in ["submission.json", "ground_truth.json", "nika.jsonl"]:
        (data / name).write_text("old")
        (folder / name).write_text("new")
    (folder / "run.json").write_text('{"agent_session_id":"old"}')
    client = RemoteClient(
        RemoteConfig(enabled=True, url="http://unused", token=TOKEN, artifact_root="")
    )

    def late(*a, **kw):
        (folder / "run.json").write_text('{"agent_session_id":"new"}')
        return pack_session_dir(data)

    monkeypatch.setattr(client, "_request", late)
    with pytest.raises(ValueError, match="changed"):
        client.pull_trial_files("e1", str(folder), agent_session_id="old")
    assert all((folder / f.name).read_text() == "new" for f in data.iterdir())


def test_single_remote_close_checks_selected_mirror_before_pull(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from nika.remote import workflows
    from nika.utils.session_store import SessionStore

    mirror = dict(
        session_id="id", session_dir=str(tmp_path), remote=True, agent_session_id="a"
    )
    SessionStore().create_session(dict(mirror, remote=False, agent_session_id="b"))
    factory = Mock()
    monkeypatch.setattr(workflows, "RemoteClient", factory)
    with pytest.raises(ValueError):
        workflows.remote_close_session("id", expected_mirror=mirror)
    factory.return_value.session_artifacts.assert_not_called()
    factory.return_value.close_session.assert_not_called()
    assert SessionStore().get_session("id")["agent_session_id"] == "b"


def test_sweep_worker_failure_drains_siblings_and_allows_retry(tmp_path, monkeypatch):
    from unittest.mock import Mock

    host = EngineHost(staging_root=tmp_path)
    first, _ = host_engine(host, "http://unused", tmp_path, tmp_path / "a")
    _, closed = host_engine(host, "http://unused", tmp_path, tmp_path / "b", "e2")
    first.stack.callback(Mock(side_effect=OSError("Docker offline")))
    monkeypatch.setattr("threading.Thread.start", Mock(side_effect=RuntimeError()))
    with pytest.raises(ExceptionGroup):
        host.sweep(now=float("inf"))
    assert closed and host._draining == {"e1": first}
    retry = Mock()
    monkeypatch.setattr("nika.remote.engines.remove_engine_container", retry)
    assert host.sweep() == ["e1"]
    retry.assert_called_once_with("engine-id")
    assert not host._draining


@pytest.mark.parametrize(
    "failure", ["wait_engine_ready", "prepare_engine_images", "sweeper"]
)
def test_engine_start_failure_rolls_back_registration(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from nika.benchmark_engine import container
    from nika.remote import engines
    from nika.remote.protocol import EngineStartRequest

    host = EngineHost(staging_root=tmp_path)
    request = EngineStartRequest(
        release="test", engine={}, results_root=str(tmp_path / "agent"), images=["lab"]
    )
    monkeypatch.setattr(engines, "engine_image", lambda _: "image")
    monkeypatch.setattr(container, "image_id", lambda _: "image-id")
    monkeypatch.setattr(container, "_docker_run_args", Mock())
    monkeypatch.setattr(
        container,
        "_run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout="id", stderr="")),
    )
    remove = Mock()
    monkeypatch.setattr(container, "remove_engine_container", remove)
    monkeypatch.setattr(engines, "remove_engine_container", remove)
    for step in ("wait_engine_ready", "prepare_engine_images"):
        monkeypatch.setattr(
            engines,
            step,
            Mock(side_effect=[RuntimeError(step), None] if failure == step else None),
        )
    start = Mock()
    monkeypatch.setattr("threading.Thread.start", start)
    if failure == "sweeper":
        start.side_effect = [RuntimeError(failure), None]
    else:
        remove.side_effect = [OSError("Docker offline"), None, None]
        if failure == "wait_engine_ready":
            start.side_effect = [RuntimeError("thread limit"), None]

    with pytest.raises(RuntimeError, match=failure) as failed:
        host.start(request)
    remove.assert_called_once_with("id")
    assert not host._engines
    if failure == "sweeper":
        assert host._sweeper is None
    else:
        assert isinstance(failed.value.__cause__, OSError)
        if failure == "wait_engine_ready":
            assert "thread limit" in failed.value.__notes__[0]
        with pytest.raises(EngineConflictError, match="draining"):
            host.start(request)
        assert host._sweeper is not None
        host.stop_all()
        assert remove.call_count == 2 and remove.call_args.args == ("id",)
    assert not host._draining
    remove.reset_mock()
    started = host.start(request)
    host.stop(started.engine_id)
    remove.assert_called_once_with("id")


@pytest.mark.parametrize("duplicate", [False, True])
def test_unpolled_lease_and_duplicate_crossing_settlement(
    tmp_path, monkeypatch, duplicate
):
    from unittest.mock import MagicMock, Mock, patch

    from nika.benchmark_engine.server import _Trials

    host = EngineHost(staging_root=tmp_path)
    hosted, closed = host_engine(host, "http://unused", tmp_path, tmp_path / "staged")
    other, _ = host_engine(
        host, "http://unused", tmp_path, tmp_path / "staged", "other"
    )
    req = REQUEST.model_copy(update={"trial_dir": str(tmp_path / "trial")})
    assert req.session_id and req.trial_dir
    a = TrialHandle(
        session_id=req.session_id, trial_dir=req.trial_dir, agent_session_id="a"
    )
    backend = Mock()
    backend.start_trial.side_effect = [
        a,
        a.model_copy(update={"agent_session_id": "b"}),
    ]
    queue = _Trials(backend)
    body = json.dumps({"request": req.model_dump(), "attempt": "A"}).encode()

    def rpc(request, **kwargs):
        op = request.full_url.rsplit("/", 1)[-1]
        args = json.loads(request.data)
        result = {
            "start_trial": queue.start,
            "stop_trial": queue.stop,
            "trial_status": queue.status,
        }[op](args)
        entry = queue._trials[a.session_id]
        queue._drain(entry)
        if op == "stop_trial":
            result = entry.status()
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps(
            {"result": result.model_dump()}
        ).encode()
        return response

    monkeypatch.setattr(urllib.request, "urlopen", rpc)
    with patch("threading.Thread.start"):
        assert host.forward("e1", "v1/start_trial", body, TOKEN)[0] == 200
        reservation = host._reservation(hosted, a.session_id)
        assert reservation and reservation.agent is None
        if duplicate:
            forward = hosted.fence._forward

            def pause(*args):
                if args[0].endswith("/trial_status"):
                    stop = json.dumps({"handle": a.model_dump()}).encode()
                    assert host.forward("e1", "v1/stop_trial", stop, TOKEN)[0] == 200
                return forward(*args)

            monkeypatch.setattr(hosted.fence, "_forward", pause)
            assert host.forward("e1", "v1/start_trial", body, TOKEN)[0] == 200
            assert queue.status({"session_id": a.session_id}).state == "stopped"
            assert host._track(other, body) is None
        else:
            with (
                patch(
                    "nika.benchmark_engine.client.EngineClient.stop_engine_trial",
                    side_effect=OSError,
                ),
                pytest.raises(ExceptionGroup),
            ):
                host.stop("e1", reason="lease expired")
            assert not closed and hosted.trials and host._reserved_trials
            with hosted.shutdown_lock:
                assert host.sweep() == []
            with patch("threading.Thread.start", side_effect=[RuntimeError(), None]):
                assert host.sweep() == ["e1"]
            assert closed and not hosted.trials and not host._reserved_trials
            backend.stop_trial.assert_called_once_with(a, status="aborted")
        assert backend.start_trial.call_count == backend.stop_trial.call_count == 1
