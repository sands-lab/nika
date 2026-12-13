"""Benchmark engines that NIKA Remote runs for an agent host (#308)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path

import pytest

from nika.benchmark_engine.container import EngineContainer
from nika.benchmark_engine.lab_host import LabHostEngineClient
from nika.benchmark_engine.protocol import EngineError, TrialHandle
from nika.benchmark_engine.schedule import EngineSessionScheduler
from nika.benchmark_engine.server import create_engine_app
from nika.remote.api import create_remote_app
from nika.remote.client import RemoteClient
from nika.remote.config import ENV_REMOTE_TOKEN, RemoteConfig
from nika.remote.engines import EngineHost, HostedEngine, agent_results_root
from tests.benchmark.test_engine_service import (
    ENDPOINTS,
    GATEWAY,
    REQUEST,
    TOKEN,
    _serve,
    _StubEngine,
)

pytestmark = pytest.mark.unit

LAB_TOKEN = "lab-host-token"


class _Engine(_StubEngine):
    """Answers with the trial folder the request named."""

    legacy = False  # Engines before separate trial records omit the agent's ID.

    def start_trial(self, request):
        super().start_trial(request)
        return TrialHandle(
            session_id=request.session_id,
            trial_dir=request.trial_dir,
            agent_session_id=None if self.legacy else f"agent-{request.session_id}",
        )


def _host_engine(
    host: EngineHost, url: str, results: Path, staging: Path, engine_id: str = "e1"
) -> tuple:
    stopped: list[bool] = []
    stack = ExitStack()
    stack.callback(stopped.append, True)
    hosted = HostedEngine(
        engine_id=engine_id,
        container=EngineContainer(
            name="engine", image="img", image_id="sha256:x", base_url=url, token=TOKEN
        ),
        results_root=results,
        staging=staging,
        stack=stack,
        deadline=time.monotonic() + host.lease_sec,
    )
    host._engines[engine_id] = hosted
    return hosted, stopped


def test_lab_host_runs_a_trial_and_returns_its_files(tmp_path, monkeypatch) -> None:
    """Lifecycle calls go through the daemon; the engine's files come back."""
    results, staging = tmp_path / "agent" / "results", tmp_path / "lab" / "staging"
    trial_dir = results / "trials" / "t1"
    engine, host = _Engine(), EngineHost(staging_root=tmp_path / "lab")
    monkeypatch.setenv(ENV_REMOTE_TOKEN, LAB_TOKEN)
    with (
        _serve(create_engine_app(engine, token=TOKEN)) as engine_url,
        _serve(create_remote_app(engines=host, token=LAB_TOKEN)) as daemon_url,
    ):
        hosted, stopped = _host_engine(host, engine_url, results, staging)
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
        old, _ = _host_engine(host, engine_url, results, staging, engine_id="e0")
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


def test_expired_lease_aborts_open_trials(tmp_path, monkeypatch) -> None:
    """A gone agent host leaves no environment behind on the lab host."""
    results = tmp_path / "agent" / "results"
    engine, host = _Engine(), EngineHost(staging_root=tmp_path / "lab")
    monkeypatch.setenv(ENV_REMOTE_TOKEN, LAB_TOKEN)
    with (
        _serve(create_engine_app(engine, token=TOKEN)) as engine_url,
        _serve(create_remote_app(engines=host, token=LAB_TOKEN)) as daemon_url,
    ):
        hosted, stopped = _host_engine(host, engine_url, results, tmp_path / "s")
        remote = RemoteClient(
            RemoteConfig(
                enabled=True, url=daemon_url, artifact_root="", token=LAB_TOKEN
            )
        )
        client = LabHostEngineClient(remote, "e1", token=TOKEN)
        trial_dir = str(results / "trials" / "t1")
        client.start_trial(REQUEST.model_copy(update={"trial_dir": trial_dir}))

        assert host.sweep(now=time.monotonic()) == []  # Lease still valid.
        assert host.sweep(now=time.monotonic() + host.lease_sec + 1) == ["e1"]
        deadline = time.monotonic() + 10
        while not stopped and time.monotonic() < deadline:
            time.sleep(0.05)
        assert stopped
        aborted = [call for call in engine.calls if call[0] == "stop_trial"]
        assert [(call[1].trial_dir, call[2]) for call in aborted] == [
            (trial_dir, "aborted")
        ]


@pytest.mark.parametrize("raw", ["results", "/", "/etc/nika", "/a/../etc", "/opt/nika"])
def test_results_root_must_not_shadow_engine_folders(raw: str) -> None:
    with pytest.raises(ValueError):
        agent_results_root(raw)


def test_trial_files_stay_inside_the_run(tmp_path) -> None:
    hosted, _ = _host_engine(
        EngineHost(staging_root=tmp_path), "http://x", Path("/srv/results"), tmp_path
    )
    assert hosted.local_path("/srv/results/trials/t1") == tmp_path / "trials" / "t1"
    for outside in ("/srv/other/t1", "/srv/results/../other"):
        with pytest.raises(ValueError):
            hosted.local_path(outside)
