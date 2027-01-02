"""Shared HTTP engine and host fixtures for protocol, lifecycle and Remote tests."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import uvicorn

from nika.benchmark_engine.container import EngineContainer
from nika.benchmark_engine.protocol import (
    AccessPolicy,
    AgentAccess,
    AgentEndpoints,
    AgentTask,
    EngineDescription,
    EngineError,
    GatewayRequest,
    Resource,
    Scores,
    TaskInfo,
    TaskList,
    TrialHandle,
    TrialRequest,
)
from nika.remote.engines import EngineHost, HostedEngine
from nika.utils.net import pick_free_port

LAB_TOKEN = "lab-host-token"
TOKEN = "engine-token"
HANDLE = TrialHandle(
    session_id="trial-1",
    trial_dir="/results/trials/t1",
    resources=[Resource(kind="nika_session", id="trial-1")],
)


ENDPOINTS = AgentEndpoints(
    gateway_url="http://127.0.0.1:9100",
    agent_url="http://host.docker.internal:9100",
    session_token="session-secret",
    phase_token="phase-secret",
    servers=["kathara_base_mcp_server", "task_mcp_server"],
)
GATEWAY = GatewayRequest(
    tool_call_limits={"diagnosis": 12, "submission": 1},
    access=AgentAccess(role="release", policy=AccessPolicy(node_roles=["host"])),
    sandbox=True,
    bind_host="0.0.0.0",
    agent_host="host.docker.internal",
)


REQUEST = TrialRequest(
    task_id="dc_clos__link_down__s__h6ad1501e0f8a",
    session_id=HANDLE.session_id,
    trial_dir=HANDLE.trial_dir,
    release="0.2.0",
    split="test",
)
# Metric names are release content; ``null`` marks a metric not graded.
SCORES = Scores(
    status="scored",
    scoring_id="rule-based",
    metrics={"detection_score": 1.0, "rca_f1": 0.5, "fault_type_f1": None},
)
assert REQUEST.task_id is not None
TASKS = TaskList(
    release="0.2.0",
    split="test",
    task_file_sha256="0" * 64,
    tasks=[
        TaskInfo(
            task_id=REQUEST.task_id,
            scenario="dc_clos",
            topo_size="s",
            resource_class="light",
            faults=["link_down"],
            label="dc_clos/link_down s host=client_0 intf=eth0",
        )
    ],
)
TASK = AgentTask(task_description="Hosts in pod 1 cannot reach the web server.")


class StubEngine:
    """Records calls and answers like an engine would."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        # Set to hold start_trial until the test releases it.
        self.release: threading.Event | None = None
        self.deploying = threading.Event()
        self.begin_error: Exception | None = None

    def describe(self, release=None):
        self.calls.append(("describe", release))
        return EngineDescription(
            api_versions=[1],
            release_id="nika-bench",
            release_version=release or "0.2.0",
        )

    def list_tasks(self, release, split):
        self.calls.append(("list_tasks", release, split))
        return TASKS

    def start_trial(self, request):
        self.calls.append(("start_trial", request))
        if request.session_id == "occupied":
            raise FileExistsError("Session already registered")
        self.deploying.set()
        if self.release is not None:
            self.release.wait(10)
        return HANDLE

    def begin(self, handle):
        self.calls.append(("begin", handle))
        if self.begin_error is not None:
            raise self.begin_error
        return TASK

    def schedule_operation(self, handle, operation):
        self.calls.append(("schedule_operation", handle, operation))
        return {}

    def agent_endpoints(self, handle, request):
        self.calls.append(("agent_endpoints", handle, request))
        return ENDPOINTS

    def close_agent_endpoints(self, handle):
        self.calls.append(("close_agent_endpoints", handle))

    def score(self, handle, *, infra_evidence=False, release=None):
        self.calls.append(("score", handle, infra_evidence, release))
        return SCORES

    def stop_trial(self, handle, *, status="finished"):
        if handle.session_id == "gone":
            raise FileNotFoundError("Session 'gone' not found")
        if handle.session_id == "broken":
            raise EngineError("undeploy failed", outcome="infra_failed")
        self.calls.append(("stop_trial", handle, status))


@contextmanager
def serve(app) -> Iterator[str]:
    port = pick_free_port("127.0.0.1")
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError(f"Engine test server failed to start on port {port}")
            time.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        assert not thread.is_alive(), f"Engine test server on port {port} did not stop"


def host_engine(
    host: EngineHost, url: str, results: Path, staging: Path, engine_id: str = "e1"
) -> tuple:
    stopped: list[bool] = []
    stack = ExitStack()
    stack.callback(stopped.append, True)
    hosted = HostedEngine(
        engine_id=engine_id,
        container=EngineContainer(
            name="engine",
            container_id="engine-id",
            image="img",
            image_id="sha256:x",
            base_url=url,
            token=TOKEN,
        ),
        results_root=results,
        staging=staging,
        stack=stack,
        deadline=time.monotonic() + host.lease_sec,
    )
    host._engines[engine_id] = hosted
    return hosted, stopped
