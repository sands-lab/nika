"""Exercise the same lifecycle races through HEAD and each published v1 queue."""

import hashlib
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from nika.benchmark_engine import server
from nika.benchmark_engine.client import EngineClient, TrialConflict
from nika.benchmark_engine.fence import (
    EngineFence,
    TrialReservation,
    fenced_engine_proxy,
)
from nika.engine_protocol import EngineError, TrialHandle, TrialStatus
from nika.remote.api import create_remote_app
from nika.remote.config import REMOTE_TOKEN_HEADER
from nika.remote.engines import EngineHost
from tests.benchmark.engine_helpers import (
    GATEWAY,
    LAB_TOKEN,
    REQUEST,
    SCORES,
    TOKEN,
    host_engine,
    serve,
)

pytestmark = pytest.mark.unit
PIN_010 = "489acb5e74e4"
FIRST_PIN_020 = "543fcae713ea"
PINS = {
    PIN_010: {
        "protocol": "387e508e4baa287907486031a0fa4953e1becbf2abc0fef41d369cffee2f78bc",
        "server": "3495f97e71a50313d8a3d592535070f965ecee40e7c7d2f19273c39823fc30d5",
    },
    # e0d61cc7be62, the current 0.2.0 pin, has the same two files.
    "5abbbbc3d90f": {
        "protocol": "90ad9d6489e438416017f951adf12df676c8027b9a51e3af46f54bdbc2a15e22",
        "server": "cb19ba9f65c0a7414635c6b4f23bcbf0a926c2133f43cd74d92bd436ad2dfc90",
    },
    FIRST_PIN_020: {
        "protocol": "ad2841b77f78cf13bdb1dd3eb05a3f0d4717cf472512bcace773bd59dbf161cf",
        "server": "10bb5076e83de2dcf74b9aa5e5fe6e6b8f34f15c675239964a0dfb7460c7c457",
    },
}
SID = "trial-1"


@pytest.fixture(params=("HEAD", *PINS), scope="module")
def service(request):
    pin = request.param
    if pin == "HEAD":
        yield server
        return
    root = Path(__file__).resolve().parents[1] / "fixtures/benchmark/engines" / pin
    # Each server must decode with its own protocol, including the handle
    # without agent_session_id. No checkout or import of a pinned runtime.
    modules = {}
    for name in ("protocol", "server"):
        ref = f"{pin}:src/nika/benchmark_engine/{name}.py"
        data = (root / f"{name}.py.txt").read_bytes()
        assert hashlib.sha256(data).hexdigest() == PINS[pin][name], ref
        source = data.decode()
        module = ModuleType(f"_pin_{pin}_{name}")
        modules[module.__name__] = module
        sys.modules[module.__name__] = module
        source = source.replace(
            "from nika.benchmark_engine.protocol import",
            f"from _pin_{pin}_protocol import",
        )
        exec(compile(source, ref, "exec"), vars(module))
    try:
        yield module
    finally:
        for name in modules:
            del sys.modules[name]


@pytest.fixture
def lab(service, tmp_path, request):
    backend = Mock()
    handles = []
    gate = threading.Event()
    gate.set()
    req = REQUEST.model_copy(
        update={
            "trial_dir": str(tmp_path / "trial"),
            "release": "0.1.0" if PIN_010 in service.__name__ else "0.2.0",
        }
    )

    def deploy(request):
        fields = dict(session_id=SID, trial_dir=request.trial_dir)
        if "agent_session_id" in service.TrialHandle.model_fields:
            fields["agent_session_id"] = "ab"[len(handles)]
        handles.append(service.TrialHandle(**fields))
        assert gate.wait(5)
        return handles[-1]

    backend.start_trial.side_effect = deploy
    with ExitStack() as stack:
        upstream = stack.enter_context(
            serve(service.create_engine_app(backend, token=TOKEN))
        )
        host = EngineHost(staging_root=tmp_path)
        hosted, closed = host_engine(host, upstream, tmp_path, tmp_path / "staged")
        direct = EngineClient(upstream, token=TOKEN)
        if getattr(request, "param", "hosted") == "local":
            proxy = stack.enter_context(fenced_engine_proxy(upstream, token=TOKEN))
            client = EngineClient(proxy.base_url, token=TOKEN)
            fence = proxy.fence
        else:
            daemon = stack.enter_context(
                serve(create_remote_app(engines=host, token=LAB_TOKEN))
            )
            client = EngineClient(
                f"{daemon}/v1/engines/e1",
                token=TOKEN,
                headers={REMOTE_TOKEN_HEADER: LAB_TOKEN},
            )
            fence = host._fence(hosted)
        stack.callback(gate.set)
        yield SimpleNamespace(
            service=service,
            host=host,
            hosted=hosted,
            closed=closed,
            client=client,
            upstream=direct,
            backend=backend,
            gate=gate,
            handles=handles,
            req=req,
            fence=fence,
        )


def start(lab, token):
    return {"request": lab.req.model_dump(mode="json"), "attempt": token}


def abort(lab, token):
    return {
        "handle": {"session_id": SID, "trial_dir": lab.req.trial_dir},
        "attempt": token,
        "status": "aborted",
    }


both_routes = pytest.mark.parametrize("lab", ("local", "hosted"), indirect=True)


@both_routes
def test_interrupted_stop_retry_keeps_original_token(lab):
    from nika.utils.session_store import launcher_nonce

    client, fence = lab.client, lab.fence
    a = client.start_trial(lab.req)
    token = client._attempt_for(a)
    assert token and client._attempt_for(a.model_copy()) is None
    # A mismatched upstream reply cannot retire this attempt, even on a
    # historical pin whose handles have no agent_session_id to fall back on.
    for foreign in (
        {"session_id": "other", "state": "stopped"},
        {
            "session_id": SID,
            "state": "stopped",
            "handle": {"session_id": "other", "trial_dir": a.trial_dir},
        },
    ):
        response = (200, json.dumps({"result": foreign}).encode(), False)
        with (
            patch.object(fence, "_forward", return_value=response),
            pytest.raises(
                EngineError, match="Engine replied for another deployment"
            ) as rejected,
        ):
            client.stop_engine_trial(a)
        assert not isinstance(rejected.value, FileExistsError)
        assert client._attempt_for(a) == token and SID in fence.trials
    send = client._call

    def interrupt(op, payload, **kwargs):
        result = send(op, payload, **kwargs)
        if result["state"] == "stopped":
            raise KeyboardInterrupt
        return result

    with patch.object(client, "_call", interrupt), pytest.raises(KeyboardInterrupt):
        client.stop_engine_trial(a)
    assert not fence.trials
    # A new start no longer replays A. Retire a separate nonce to force
    # the same conflict at this point in the schedule.
    send("stop_trial", abort(lab, "conflict"))
    context = launcher_nonce.set("conflict")
    try:
        with pytest.raises(TrialConflict, match="retired"):
            client.start_trial(lab.req)
    finally:
        launcher_nonce.reset(context)
    paused, resume = threading.Event(), threading.Event()
    wire = {}

    def hold(op, payload, **kwargs):
        result = send(op, payload, **kwargs)
        wire[op] = payload["attempt"]
        if op == "start_trial":
            paused.set()
            assert resume.wait(10)
        return result

    with patch.object(client, "_call", hold), ThreadPoolExecutor(1) as workers:
        future = workers.submit(client.start_trial, lab.req)
        try:
            assert paused.wait(5)
            deployed = lab.upstream._await(
                "trial_status", {"session_id": SID}, "deployed"
            )
            client.stop_engine_trial(a, status="aborted")
        finally:
            resume.set()
        b = future.result(timeout=5)
    assert wire["stop_trial"] == token != wire["start_trial"]
    assert client._attempt_for(a) is None
    assert client._attempt_for(b) == fence.trials[SID].attempt == wire["start_trial"]
    assert lab.upstream._status("trial_status", {"session_id": SID}) == deployed
    assert deployed.handle == b
    lab.backend.stop_trial.assert_called_once_with(lab.handles[0], status="finished")
    assert lab.backend.stop_trial.call_args.args[0] is lab.handles[0]
    if fence is lab.hosted.fence:
        assert list(lab.host._reserved_trials.values()) == [fence.trials[SID]]
    client.stop_engine_trial(b)


@pytest.mark.parametrize("delayed", ["begin", "trial_status"])
@both_routes
def test_delayed_preparation_cannot_reach_replacement(lab, delayed):
    client, fence = lab.client, lab.fence
    other = EngineClient(client.base_url, token=TOKEN, headers=client.headers)
    lab.backend.begin.side_effect = lambda h: lab.service.AgentTask(
        task_description="task A" if h is lab.handles[0] else "task B"
    )
    a = client.start_trial(lab.req)
    token = client._attempt_for(a)
    send = client._call
    paused, resume = threading.Event(), threading.Event()
    replies = []

    def hold(op, payload, **kwargs):
        if op == delayed and threading.current_thread() is worker:
            assert payload["attempt"] == token
            paused.set()
            assert resume.wait(10)
            result = send(op, payload, **kwargs)
            replies.append(result)
            return result
        return send(op, payload, **kwargs)

    with patch.object(client, "_call", hold), ThreadPoolExecutor(1) as pool:
        worker = pool.submit(threading.current_thread).result()
        future = pool.submit(client.begin, a)
        try:
            assert paused.wait(5)
            if delayed == "trial_status":
                lab.upstream._await("trial_status", {"session_id": SID}, "ready")
            client.stop_engine_trial(a)
            b = other.start_trial(lab.req)
            if delayed == "trial_status":
                assert other.begin(b).task_description == "task B"
            with patch.object(
                fence, "_forward", side_effect=AssertionError
            ) as upstream:
                resume.set()
                with pytest.raises(
                    EngineError,
                    match="was stopped"
                    if delayed == "trial_status"
                    else "Deployment changed",
                ):
                    future.result(timeout=5)
                upstream.assert_not_called()
        finally:
            resume.set()
    if delayed == "trial_status":
        assert replies == [{"session_id": SID, "state": "stopped"}]
        assert [
            c.args[0] is h
            for c, h in zip(lab.backend.begin.call_args_list, lab.handles, strict=True)
        ] == [True, True]
    else:
        lab.backend.begin.assert_not_called()
    other.stop_engine_trial(b)


@both_routes
def test_retired_operations_cannot_reach_current_handle(lab):
    client, fence = lab.client, lab.fence
    a = client.start_trial(lab.req)
    attempt = client._attempt_for(a)
    assert attempt
    # Finish outside the originating client so it still holds the old binding.
    client._await("stop_trial", abort(lab, attempt), "stopped")
    b = client.start_trial(lab.req)
    calls = {
        "begin": lambda: client.begin(a),
        "agent_endpoints": lambda: client.agent_endpoints(a, GATEWAY),
        "schedule_operation": lambda: client.schedule_operation(a, "prepare"),
        "close_agent_endpoints": lambda: client.close_agent_endpoints(a),
        "fault_check": lambda: client.fault_check(a),
        "score": lambda: client.score(a),
    }
    with patch.object(fence, "_forward", side_effect=AssertionError) as upstream:
        with patch.object(client, "_call", wraps=client._call) as send:
            for op, call in calls.items():
                with pytest.raises(TrialConflict, match="Deployment changed"):
                    call()
                name, args = send.call_args.args
                assert name == op and args["attempt"] == attempt
                if lab.service is server and op != "fault_check":
                    # Even an otherwise valid B handle cannot override A's token.
                    with pytest.raises(EngineError, match="Deployment attempt changed"):
                        lab.upstream._call(op, {**args, "handle": b.model_dump()})
        with pytest.raises(TrialConflict):
            client._call("score", {"handle": abort(lab, attempt)["handle"]})
        upstream.assert_not_called()
    client.stop_engine_trial(b)


@both_routes
def test_closed_grading_is_exclusive_and_expires_on_reuse(lab):
    client, fence = lab.client, lab.fence
    a = client.start_trial(lab.req)
    attempt = client._attempt_for(a)
    client.stop_engine_trial(a)
    with pytest.raises(TrialConflict):
        client._call("score", {"handle": a.model_dump(), "attempt": attempt})
    if a.agent_session_id:

        def grade(*args, **kwargs):
            with pytest.raises(TrialConflict, match="Grading in progress"):
                client._call("start_trial", start(lab, "blocked"))
            return SCORES

        lab.backend.score.side_effect = grade
        assert client.score(a) == SCORES
        if fence is lab.hosted.fence:
            # A rejected start must not invalidate the closed owner's grade.
            bad = start(lab, "bad-attempt")
            bad["request"]["trial_dir"] = "/outside/results/t1"
            status, _ = lab.host.forward(
                "e1", "v1/start_trial", json.dumps(bad).encode(), TOKEN
            )
            assert status == 409
            assert SID in fence.graders
            assert client.score(a) == SCORES
    else:
        with pytest.raises(TrialConflict):
            client.score(a)
    b = client.start_trial(lab.req)
    with patch.object(fence, "_forward", side_effect=AssertionError) as upstream:
        with pytest.raises(TrialConflict):
            client.score(a)
        upstream.assert_not_called()
    client.stop_engine_trial(b)


@both_routes
def test_abort_during_initial_dispatch_drains_without_retry(lab):
    client, fence = lab.client, lab.fence
    forward = fence._forward
    paused, resume = threading.Event(), threading.Event()

    def hold(path, body):
        if path == "v1/start_trial":
            paused.set()
            assert resume.wait(10)
        return forward(path, body)

    with patch.object(fence, "_forward", hold), ThreadPoolExecutor(1) as workers:
        future = workers.submit(client._call, "start_trial", start(lab, "A"))
        try:
            assert paused.wait(5)
            with pytest.raises(EngineError, match="502"):
                client._call("stop_trial", abort(lab, "A"))
        finally:
            resume.set()
        future.result(timeout=5)
    assert not fence.trials and not lab.host._reserved_trials
    assert lab.upstream._status("trial_status", {"session_id": SID}).state == "stopped"
    lab.backend.stop_trial.assert_called_once_with(lab.handles[0], status="aborted")


def test_begin_in_flight_blocks_teardown_and_reuse(lab):
    client = lab.client
    a = client.start_trial(lab.req)
    fence = lab.hosted.fence
    forward = fence._forward
    lab.backend.begin.return_value = lab.service.AgentTask(task_description="task A")

    def pause(path, body):
        if path == "v1/begin":
            with pytest.raises(EngineError, match="502"):
                client._call("stop_trial", abort(lab, client._attempt_for(a)))
            with pytest.raises(TrialConflict):
                client._call("start_trial", start(lab, "B"))
            lab.backend.stop_trial.assert_not_called()
        return forward(path, body)

    with patch.object(fence, "_forward", pause):
        assert client.begin(a).task_description == "task A"
    client.stop_engine_trial(a)


def test_proxy_close_joins_partial_request(monkeypatch):
    import socket

    from nika.benchmark_engine.fence import _Handler
    from nika.engine_protocol import ENGINE_TOKEN_HEADER

    admitted = threading.Event()
    handlers = []
    post = _Handler.do_POST

    def receive(handler):
        handlers.append(threading.current_thread())
        admitted.set()
        post(handler)

    monkeypatch.setattr(_Handler, "do_POST", receive)
    body = json.dumps({"request": REQUEST.model_dump(), "attempt": "A"}).encode()
    # The proxy must reject an incomplete request before any upstream dispatch.
    dispatch = Mock(side_effect=AssertionError)
    monkeypatch.setattr(EngineFence, "forward", dispatch)
    with socket.socket() as sock:
        sock.settimeout(5)
        with fenced_engine_proxy("http://127.0.0.1:1", token=TOKEN) as proxy:
            sock.connect(("127.0.0.1", proxy.server_port))
            sock.sendall(
                (
                    f"POST /v1/start_trial HTTP/1.0\r\n{ENGINE_TOKEN_HEADER}: {TOKEN}\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode()
            )
            assert admitted.wait(5)
        assert not handlers[0].is_alive()
        assert b"503 Service Unavailable" in sock.recv(4096)
        try:
            sock.sendall(body)
        except OSError:
            pass
    dispatch.assert_not_called()
    assert not proxy.fence.trials


@both_routes
@pytest.mark.parametrize("deployed", [False, True])
def test_delayed_abandon_never_stops_replacement(lab, deployed):
    client = lab.client
    send = client._call
    delayed = {}
    lab.gate.clear()

    def interrupt(operation, payload, **kwargs):
        if operation == "start_trial":
            assert send(operation, payload)["state"] == "deploying"
            if deployed:
                lab.gate.set()
                lab.upstream._await("trial_status", {"session_id": SID}, "deployed")
            raise KeyboardInterrupt
        assert operation == "stop_trial"
        delayed.update(payload)
        raise TimeoutError

    with patch.object(client, "_call", interrupt), pytest.raises(KeyboardInterrupt):
        client.start_trial(lab.req)
    lab.gate.set()
    a = client._await(
        "trial_status", {"session_id": SID, "attempt": delayed["attempt"]}, "deployed"
    ).handle
    assert a
    client._await(
        "stop_trial",
        {"handle": a.model_dump(), "attempt": delayed["attempt"]},
        "stopped",
    )
    b = client._await("start_trial", start(lab, "B"), "deployed")
    assert send("stop_trial", delayed)["state"] == "stopped"
    assert client.attempt_fenced
    internal = lab.hosted.client()
    assert internal._status("trial_status", {"session_id": SID}) == b
    assert internal.attempt_fenced is (lab.service is server)
    assert lab.upstream._status("trial_status", {"session_id": SID}) == b
    lab.backend.stop_trial.assert_called_once_with(lab.handles[0], status="finished")


def test_duplicate_poll_cannot_observe_replacement(lab, monkeypatch):
    client = lab.client
    a = client._await("start_trial", start(lab, "A"), "deployed")
    fence = lab.hosted.fence
    forward = fence._forward

    def pause(path, body):
        monkeypatch.setattr(fence, "_forward", forward)
        assert path == "v1/trial_status"
        client._await(
            "stop_trial", {"handle": a.handle.model_dump(), "attempt": "A"}, "stopped"
        )
        client._await("start_trial", start(lab, "B"), "deployed")
        return forward(path, body)

    monkeypatch.setattr(fence, "_forward", pause)
    with pytest.raises(TrialConflict, match="Deployment changed"):
        client._call("start_trial", start(lab, "A"))
    assert len(lab.handles) == 2 and lab.backend.stop_trial.call_count == 1


def test_recovery_stop_requires_confirmation_for_the_original_session():
    fence = EngineFence("http://unused", token=TOKEN)
    body = json.dumps(
        {"handle": {"session_id": SID, "agent_session_id": "old", "trial_dir": "/t"}}
    ).encode()
    replies = [
        (
            200,
            json.dumps({"result": {"session_id": sid, "state": "stopped"}}).encode(),
            True,
        )
        for sid in ("other", SID)
    ]
    with patch.object(fence, "_forward", side_effect=replies) as send:
        status, raw = fence.forward("v1/stop_trial", body, TOKEN)
        assert status == 409 and json.loads(raw)["error_type"] == "EngineError"
        assert fence.forward("v1/stop_trial", body, TOKEN)[0] == 200
        assert send.call_count == 2


def test_ordinary_stop_excludes_start_in_both_orders(lab, monkeypatch):
    client = lab.client
    handle = {
        "handle": {
            "session_id": SID,
            "trial_dir": lab.req.trial_dir,
            "agent_session_id": "old",
        }
    }
    fence = lab.host._fence(lab.hosted)
    forward = fence._forward
    blocked = []

    def pause(path, body):
        monkeypatch.setattr(fence, "_forward", forward)
        assert path == "v1/stop_trial"
        with pytest.raises(TrialConflict):
            client._call("start_trial", start(lab, "blocked"))
        blocked.append(True)
        return forward(path, body)

    monkeypatch.setattr(fence, "_forward", pause)
    if FIRST_PIN_020 in lab.service.__name__:
        # This pin rejects the identified recovery handle at decoding.
        with pytest.raises(EngineError, match="agent_session_id"):
            client._call("stop_trial", handle)
    else:
        client._await("stop_trial", handle, "stopped")
    assert blocked and not lab.handles
    a = client.start_trial(lab.req)
    client.stop_engine_trial(a)
    with patch.object(fence, "_forward", side_effect=AssertionError):
        assert (
            client._call("stop_trial", {"handle": a.model_dump()})["state"] == "stopped"
        )
    calls = lab.backend.stop_trial.call_count
    b = client.start_trial(lab.req)
    handle["handle"]["agent_session_id"] = "unrelated"
    with pytest.raises(TrialConflict):
        client._call("stop_trial", handle)
    assert lab.backend.stop_trial.call_count == calls
    assert lab.upstream._status("trial_status", {"session_id": SID}).handle == b


@both_routes
def test_stop_without_identity_recovers_only_an_unreserved_session(lab):
    """A failed start, or a trial of an older engine, records no agent ID."""
    handle = TrialHandle(session_id=SID, trial_dir=lab.req.trial_dir)
    lab.client.stop_engine_trial(handle)
    lab.backend.stop_trial.reset_mock()
    # A previous frontend's deployment, unknown to this fence.
    lab.upstream._await(
        "start_trial", {"request": start(lab, "")["request"]}, "deployed"
    )
    if lab.service is server:
        # This engine tracks owners itself and keeps an identified deployment.
        with pytest.raises(EngineError, match="another attempt"):
            lab.client.stop_engine_trial(handle, status="aborted")
        lab.upstream.stop_engine_trial(lab.handles[0], status="aborted")
    else:
        lab.client.stop_engine_trial(handle, status="aborted")
    lab.backend.stop_trial.assert_called_once_with(lab.handles[0], status="aborted")
    current = lab.client.start_trial(lab.req)
    with pytest.raises(TrialConflict, match="Missing deployment identity"):
        lab.client.stop_engine_trial(handle)
    assert lab.backend.stop_trial.call_count == 1
    lab.client.stop_engine_trial(current)


@both_routes
def test_launcher_stops_the_attempt_of_a_dead_worker(lab):
    from nika.utils.session_store import launcher_nonce

    handle = TrialHandle(session_id=SID, trial_dir=lab.req.trial_dir)
    lab.client.stop_attempt(handle, "never-started", wait=True)
    lab.backend.stop_trial.assert_not_called()
    token = launcher_nonce.set("dead")
    try:
        lab.client.start_trial(lab.req)
    finally:
        launcher_nonce.reset(token)
    with pytest.raises(TrialConflict):
        lab.client.stop_attempt(handle, "other", wait=True)
    lab.client.stop_attempt(handle, "dead", wait=True)
    lab.backend.stop_trial.assert_called_once_with(lab.handles[0], status="aborted")
    assert not lab.fence.trials
    lab.client.stop_engine_trial(lab.client.start_trial(lab.req))


@pytest.mark.parametrize("abandon", [True, False])
def test_failed_without_handle_releases_staging(lab, abandon):
    lab.backend.start_trial.side_effect = RuntimeError("deployment failed")
    with pytest.raises(EngineError, match="deployment failed"):
        lab.client._await("start_trial", start(lab, "A"), "deployed")
    if abandon:
        assert lab.client._call("stop_trial", abort(lab, "A"))["state"] == "stopped"
        assert not lab.host._reserved_trials
    lab.host.stop("e1")
    assert lab.closed and not lab.hosted.retry_abort and not lab.host._reserved_trials
    lab.backend.stop_trial.assert_not_called()


def test_delayed_initial_post_retains_staging(lab):
    host, hosted = lab.host, lab.hosted
    client = lab.client
    client.stop_engine_trial(client.start_trial(lab.req))
    fence = hosted.fence
    forward = fence._forward
    held = []

    def timeout(request, **kwargs):
        held.append(request)
        raise TimeoutError

    body = json.dumps(start(lab, "B")).encode()
    with patch("urllib.request.urlopen", timeout):
        assert host.forward("e1", "v1/start_trial", body, TOKEN)[0] == 502
    generation = host._reservation(hosted, SID)
    assert generation and generation.ambiguous and not generation.dispatch_acked
    host_engine(
        host, lab.upstream.base_url, hosted.results_root, hosted.staging, "other"
    )
    with patch("nika.remote.engines.shutil.rmtree") as remove:
        status, raw = host.forward("e1", "v1/start_trial", body, TOKEN)
        if lab.service is server:
            assert status != 200
        else:
            assert status == 502, raw
            assert (
                host.forward(
                    "e1", "v1/stop_trial", json.dumps(abort(lab, "B")).encode(), TOKEN
                )[0]
                == 502
            )
        assert host.forward("other", "v1/start_trial", body, TOKEN)[0] == 409
        assert forward("v1/start_trial", held[0].data)[0] == 200
        lab.upstream._await("trial_status", {"session_id": SID}, "deployed")
        assert SID in hosted.trials and list(host._reserved_trials.values()) == [
            generation
        ]
        assert host.forward("other", "v1/start_trial", body, TOKEN)[0] == 409
        remove.assert_not_called()
    assert len(lab.handles) == 2 and lab.backend.stop_trial.call_count == 1
    if lab.service is not server:
        assert host.forward("e1", "v1/start_trial", body, TOKEN)[0] == 409
        assert host._reserved_trials
    host.stop("e1")
    assert lab.closed and not host._reserved_trials


def test_failed_handle_is_preserved_and_unverified_failure_stays_reserved():
    client = Mock(attempt_fenced=False)
    reservation = TrialReservation("e", SID, "/dir", attempt="B", ambiguous=True)
    client._status.return_value = TrialStatus(session_id=SID, state="failed")
    with pytest.raises(RuntimeError, match="owner unresolved"):
        reservation.resolve_handle(client)
    client._status.return_value = TrialStatus(session_id=SID, state="deploying")
    handle = TrialHandle(session_id=SID, trial_dir="/dir", agent_session_id="b")
    client._await.return_value = TrialStatus(
        session_id=SID, state="failed", handle=handle
    )
    assert reservation.resolve_handle(client) == handle
    reservation.trial_dir = "/other"
    with pytest.raises(RuntimeError):
        reservation.resolve_handle(client)


@pytest.mark.parametrize("prior", ["empty", "stopped", "active"])
def test_head_cancel_overtakes_post_and_client_recovers(prior):
    backend = Mock()
    backend.start_trial.side_effect = [
        TrialHandle(
            session_id=SID, trial_dir="/results/trials/t1", agent_session_id=agent
        )
        for agent in ("a", "b")
    ]
    with serve(server.create_engine_app(backend, token=TOKEN)) as url:
        client = EngineClient(url, token=TOKEN)
        owner = EngineClient(url, token=TOKEN)
        a = None
        if prior != "empty":
            a = owner.start_trial(REQUEST)
            if prior == "stopped":
                owner.stop_engine_trial(a)
        send = client._call
        delayed = {}

        def overtake(op, payload, **kwargs):
            if op == "start_trial":
                delayed.update(payload)
                raise KeyboardInterrupt
            return send(op, payload, **kwargs)

        with patch.object(client, "_call", overtake), pytest.raises(KeyboardInterrupt):
            client.start_trial(REQUEST)
        if prior == "active":
            assert a and backend.stop_trial.call_count == 0
            with pytest.raises(FileExistsError):
                client.start_trial(REQUEST)
            owner.stop_engine_trial(a)
        assert not client._pending_aborts
        with pytest.raises(TrialConflict, match="already retired"):
            send("start_trial", delayed)
        current = client.start_trial(REQUEST)
        assert client.attempt_fenced
        with patch.object(client, "_call", wraps=send) as calls:
            token = client._attempt_for(current)
            assert token
            client.stop_engine_trial(current)
            assert calls.call_args_list[0].args[1]["attempt"] == token
        assert (
            backend.start_trial.call_count
            == backend.stop_trial.call_count
            == (1 if prior == "empty" else 2)
        )


def test_release_client_closes_proxy_before_container(tmp_path, monkeypatch):
    import socket
    from urllib.parse import urlsplit

    from nika.benchmark_engine import container
    from nika.workflows.benchmark.engine_lifecycle import release_engine_client

    with serve(server.create_engine_app(Mock(), token=TOKEN)) as upstream:

        def ready(service):
            service.base_url = upstream
            service.token = TOKEN

        monkeypatch.setattr(container, "wait_engine_ready", ready)
        monkeypatch.setattr(container, "resolve_engine_image", lambda pin: "image")
        monkeypatch.setattr(container, "image_id", lambda name: "image-id")
        monkeypatch.setattr(container, "_docker_run_args", Mock())
        monkeypatch.setattr(
            container,
            "_run",
            Mock(return_value=subprocess.CompletedProcess([], 0, "cid", "")),
        )

        def remove(cid):
            assert cid == "cid"
            with pytest.raises(ConnectionRefusedError):
                socket.create_connection(address, timeout=2)

        removed = Mock(side_effect=remove)
        monkeypatch.setattr(container, "remove_engine_container", removed)
        with release_engine_client({}, results_root=tmp_path, name="test") as (
            client,
            _,
        ):
            assert (
                client.container
                and client.base_url == client.container.base_url != upstream
            )
            url = urlsplit(client.base_url)
            assert url.hostname == "127.0.0.1" and url.port
            address = (url.hostname, url.port)
            with socket.create_connection(address, timeout=2):
                pass
        removed.assert_called_once()


def test_head_fence_aborts_undelivered_start():
    backend = Mock()
    with serve(server.create_engine_app(backend, token=TOKEN)) as url:
        fence = EngineFence(url, token=TOKEN)
        body = json.dumps({"request": REQUEST.model_dump(), "attempt": "A"}).encode()
        with patch("urllib.request.urlopen", side_effect=TimeoutError):
            assert fence.forward("v1/start_trial", body, TOKEN)[0] == 502
        cancel = json.dumps(
            {
                "handle": {"session_id": SID, "trial_dir": REQUEST.trial_dir},
                "attempt": "A",
            }
        ).encode()
        assert fence.forward("v1/stop_trial", cancel, TOKEN)[0] == 200
        assert not fence.trials
        with pytest.raises(TrialConflict, match="retired"):
            fence.client._call("start_trial", json.loads(body))
        backend.start_trial.assert_not_called()
        backend.stop_trial.assert_not_called()


def test_serialized_handle_or_client_cannot_begin_or_poll_replacement(lab):
    import pickle

    from nika.benchmark_engine.protocol import AgentTask

    lab.backend.begin.return_value = AgentTask(task_description="task A")
    a = lab.client.start_trial(lab.req)
    copied_handle = pickle.loads(pickle.dumps(a))
    copied_client = pickle.loads(pickle.dumps(lab.client))
    with pytest.raises(TrialConflict):
        lab.client.begin(copied_handle)
    with pytest.raises(TrialConflict):
        copied_client.begin(a)
    lab.backend.begin.assert_not_called()
    lab.client.stop_engine_trial(a)
    if lab.service is server:
        other = EngineClient(lab.upstream.base_url, token=TOKEN)
        direct_b = other.start_trial(lab.req)
        other.begin(direct_b)
        with pytest.raises(EngineError, match="owner changed"):
            lab.upstream._status(
                "trial_status",
                {
                    "session_id": SID,
                    "agent_session_id": copied_handle.agent_session_id,
                },
            )
        other.stop_engine_trial(direct_b)


def test_agentless_isolated_scorer_reads_private_snapshot(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from nika.benchmark_engine.protocol import Scores
    from nika.workflows.eval.session import TrialChanged, score_trial

    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    live_dir = tmp_path / "results" / "trials" / "t1"
    live_dir.mkdir(parents=True)
    run_meta = {
        "session_id": SID,
        "status": "finished",
        "session_dir": str(live_dir),
        "scoring_id": "rule-based",
    }
    (live_dir / "run.json").write_text(json.dumps(run_meta))
    (live_dir / "submission.json").write_text('{"answer": "A"}')
    (live_dir / "ground_truth.json").write_text('{"root_causes": ["a"]}')

    seen_answers: list[str] = []

    class _FakeScorer:
        def score(self, handle, **_kwargs):
            # Replace live directory while the isolated scorer runs.
            (live_dir / "submission.json").write_text('{"answer": "B"}')
            (live_dir / "run.json").write_text(
                json.dumps({**run_meta, "agent_session_id": "b"})
            )
            seen_answers.append(
                json.loads((handle.trial_path / "submission.json").read_text())[
                    "answer"
                ]
            )
            assert handle.trial_path != live_dir
            return Scores(status="scored", scoring_id="rule-based", metrics={})

    @contextmanager
    def fake_scorer(trial_dir, _engine, **_kwargs):
        assert trial_dir != live_dir
        yield _FakeScorer()

    monkeypatch.setattr("nika.workflows.eval.session.trial_scorer", fake_scorer)
    engine = EngineClient(
        "http://127.0.0.1:1",
        token=TOKEN,
        container=SimpleNamespace(image_id="img"),  # type: ignore[arg-type]
    )
    handle = TrialHandle(session_id=SID, trial_dir=str(live_dir))
    with pytest.raises(TrialChanged):
        score_trial(engine, handle, result_dir=tmp_path / "results")
    assert seen_answers == ["A"]
    assert not (live_dir / "eval_metrics.json").exists()


def test_agent_ready_waits_for_the_timeline(lab):
    """A schedule may release its agent after the ceiling of a short request."""
    from nika.benchmark_engine.client import SETTLE_TIMEOUT_SEC

    handle = lab.client.start_trial(lab.req)
    seen = []

    def record(request, timeout=None):
        seen.append(timeout)
        raise TimeoutError

    with patch("urllib.request.urlopen", record):
        with pytest.raises(EngineError):
            lab.client.schedule_operation(handle, "agent-ready")
        lab.hosted.fence._forward("v1/schedule_operation", b"{}")
    assert seen == [SETTLE_TIMEOUT_SEC] * 2


@pytest.mark.parametrize(
    ("header", "expected_status"),
    [
        ("not-an-int", 400),
        ("-5", 400),
        (str(65 * 1024 * 1024), 413),
    ],
)
def test_fence_proxy_rejects_bad_content_length(header, expected_status):
    import socket

    with fenced_engine_proxy("http://127.0.0.1:1", token=TOKEN, api_version=1) as proxy:
        host, port = proxy.server_address
        raw_req = (
            f"POST /v1/describe HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Content-Length: {header}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode()
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(raw_req)
            reply = sock.recv(4096).decode("latin1")
        assert reply.startswith(f"HTTP/1.0 {expected_status} ") or reply.startswith(
            f"HTTP/1.1 {expected_status} "
        ), reply
