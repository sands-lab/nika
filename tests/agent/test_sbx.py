from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, MagicMock, call, patch

import pytest

from agent.runtime.task import Task
from nika.agents.registry import BUILTIN_AGENTS, AgentSpec, get_agent_spec
from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.manager import SandboxManager
from nika.agents.sandbox.model_proxy import require_anthropic_messages_route
from nika.agents.sandbox.sbx import backend as sbx_backend
from nika.agents.sandbox.sbx.agents import (
    native_sbx_agent,
    required_sbx_template_images,
    sbx_template_image,
)
from nika.agents.sandbox.sbx.client import (
    ensure_sbx_daemon,
    require_sbx_authenticated,
    run_sbx,
    run_sbx_checked,
)
from nika.agents.sandbox.sbx.policy import sanitize_sandbox_name
from nika.agents.sandbox.sbx.proxy import (
    ensure_sbx_proxy_config,
    resolve_sbx_upstream_proxy,
    sbx_daemon_running,
    sbx_process_env,
)
from nika.agents.sandbox.workspace import (
    agent_workspaces_root,
    cleanup_workspace,
    collect_artifacts,
    opaque_agent_workspace_dir,
    prepare_workspace,
    trace_mirror,
)
from nika.run_config import default_run_config, set_run_config

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolate_sbx_locks")]


_HOST_SUBMISSION = {
    "diagnosis_report": "frozen report",
    "is_anomaly": True,
    "root_causes": [{"resource_id": "link/a:eth0--b:eth0", "fault_type": "link_down"}],
}


class _SandboxSession(SimpleNamespace):
    def deployment(self):
        return {"scenario_name": self.scenario_name, "backend": self.backend}


def _sbx_config(**overrides):
    """Sandbox config for the sbx backend, whatever the host config selects."""
    return replace(resolve_sandbox_config(**overrides), backend="sbx")


@pytest.mark.parametrize(
    ("agent_type", "sbx_agent", "template"),
    [
        ("cli.codex", "codex", "codex"),
        ("cli.claude", "claude", "claude-code"),
        ("cli.opencode", "shell", "shell"),
        ("cli.dsh", "shell", "shell"),
        ("sdk.codex_sdk", "shell", "shell"),
        ("sdk.claude_sdk", "shell", "shell"),
        ("community.sade", "shell", "shell"),
        ("byo.langgraph", "shell", "shell"),
        ("byo.mcp_agent", "shell", "shell"),
        ("byo.autogen", "shell", "shell"),
    ],
)
def test_sandbox_creation_uses_the_preloaded_image(agent_type, sbx_agent, template):
    [pinned] = required_sbx_template_images(agent_type)
    assert pinned.startswith(f"docker/sandbox-templates:{template}-docker@sha256:")
    assert required_sbx_template_images("mock", agent_type) == [pinned]
    assert native_sbx_agent(agent_type) == sbx_agent
    assert sbx_template_image(sbx_agent) == pinned

    set_run_config(default_run_config())
    backend = sbx_backend.SbxBackend(resolve_sandbox_config())

    assert backend.build_create_command(
        sandbox_name="nika-test",
        sbx_agent=sbx_agent,
        workspace_dir=Path("/tmp/ws"),
    ) == [
        "create",
        "--name",
        "nika-test",
        "--template",
        pinned,
        sbx_agent,
        "/tmp/ws",
        "--cpus",
        "2",
        "-m",
        "4g",
    ]


def test_bundled_agents_construct_without_the_host_package(tmp_path: Path) -> None:
    """Build each harness in a fresh process with no editable host imports."""
    # -I -S skips user paths and editable .pth files. Restore only dependencies
    # and the workspace, and block the host even if installed as a wheel.
    script = """
import os, sys
sys.path.extend([os.getcwd(), *sys.argv[1:]])
sys.modules["nika"] = None
from agent.runtime.__main__ import create_agent
from agent.runtime.task import current_task
assert os.path.samefile(sys.modules["agent"].__file__, "agent/__init__.py")
instance = create_agent(current_task())
assert os.path.commonpath([os.getcwd(), sys.modules[type(instance).__module__].__file__]) == os.getcwd()
assert sys.modules["nika"] is None
print("ok")
"""
    deps = dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib"))

    def construct(spec: AgentSpec) -> None:
        workspace = tmp_path / spec.id
        SandboxManager._bundle_agent_sources(workspace, spec)
        task = Task(
            session_id="s1",
            agent_class=spec.class_path,
            task_description="diagnose",
            model="m1",
            llm_provider=min(spec.providers),
            mcp_servers={
                "task_mcp_server": {
                    "transport": "http",
                    "url": "http://gw/mcp",
                    "headers": {},
                }
            },
        )
        (workspace / "task.json").write_text(task.to_json(), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-c", script, *deps],
            capture_output=True,
            text=True,
            cwd=workspace,
            env={
                "AGENT_WORKSPACE": str(workspace),
                "NIKA_STATE_DIR": str(tmp_path / f"state-{spec.id}"),
                "PATH": "/usr/bin:/bin",
            },
            timeout=60,
        )
        assert proc.returncode == 0 and "ok" in proc.stdout.splitlines(), (
            spec.id,
            proc.stderr,
        )

    agents = [spec for spec in BUILTIN_AGENTS if spec.template is not None]
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(construct, agents))


def test_trace_mirror_keeps_host_freeze_authoritative(tmp_path) -> None:
    """In-VM SDK traces reach the host live, minus planted freezes and other phases."""
    from nika.agents.sandbox.workspace import TraceMirror

    source = tmp_path / "workspace" / "messages.jsonl"
    source.parent.mkdir()
    dest = tmp_path / "session" / "messages.jsonl"
    dest.parent.mkdir()
    mirror = TraceMirror(source, dest)

    def event(phase: str, name: object, **fields) -> str:
        return (
            json.dumps({"phase": phase, "event": name, **fields}, ensure_ascii=False)
            + "\n"
        )

    depth = sys.getrecursionlimit() + 1
    malformed = ["not json", "[" * depth + "]" * depth, "1" * 5001]
    source.write_text(
        "\n".join(malformed)
        + "\n"
        + event("diagnosis", [])
        + event("diagnosis", 42)
        + event("diagnosis", "llm_end", text="bgp\u2028down\ud800")
        + event("diagnosis", "diagnosis_frozen", report="planted")
        + '{"phase": "diagnosis", "event": "tool_start"',  # incomplete line
        encoding="utf-8",
        errors="backslashreplace",
    )
    dest.mkdir()
    with pytest.raises(IsADirectoryError):
        mirror.sync()
    dest.rmdir()
    mirror.sync()
    row = json.loads(dest.read_text(encoding="utf-8"))
    assert row["event"] == "llm_end"
    assert row["text"] == "bgp\u2028down\ud800"

    with source.open("a", encoding="utf-8") as handle:
        handle.write("}\n")
    mirror.set_phase("submission")
    # Diagnosis events written after the host froze the report are dropped.
    with source.open("a", encoding="utf-8") as handle:
        handle.write(event("diagnosis", "llm_end", text="late"))
        handle.write(event("submission", "tool_start", tool={"name": "submit"}))
        handle.write(event("submission", "agent_error"))
    mirror.close_phase_on_host("submission")
    mirror.stop()
    with dest.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    assert [(r["phase"], r["event"]) for r in rows] == [
        ("diagnosis", "llm_end"),
        ("diagnosis", "tool_start"),
        ("submission", "tool_start"),
    ]


@pytest.fixture
def workspace_root(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    monkeypatch.setattr(
        "nika.agents.sandbox.workspace.agent_workspaces_root", lambda: root
    )
    return root


def _plant_artifacts(root: Path, *, submitted: bool, trace: str) -> None:
    """Try to replace the host's task, trace and submission from the workspace."""
    (root / "task.json").write_bytes(b"\xff")
    (root / "messages.jsonl").write_text(trace, encoding="utf-8")
    answer = {"is_anomaly": False, "root_causes": []} if submitted else {}
    (root / "submission.json").write_text(json.dumps(answer), encoding="utf-8")


def _check_collected(session, root: Path, *, submitted: bool) -> dict:
    directory = Path(session.session_dir)
    assert not root.exists()
    assert not (directory / "messages.jsonl").exists()
    submission = directory / "submission.json"
    if submitted:
        assert json.loads(submission.read_text()) == _HOST_SUBMISSION
    else:
        assert not submission.exists()
    manifest_file = directory / "sandbox_manifest.json"
    assert manifest_file.is_file()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["session_id"] == session.agent_session_id
    assert "session_dir" not in manifest
    assert str(directory) not in json.dumps(manifest)
    return manifest


@pytest.mark.parametrize(
    ("agent", "provider", "model", "scenario", "submitted"),
    [
        ("sdk.codex_sdk", "openai", "gpt-test", "campus_lan", True),
        ("sdk.claude_sdk", "deepseek", "deepseek-v4-flash", "simple_bgp", False),
    ],
)
def test_sandbox_task_and_artifacts_keep_host_state_private(
    tmp_path, workspace_root, agent, provider, model, scenario, submitted
):
    assert "nika" not in str(agent_workspaces_root()).lower()
    case_key = "campus_lan__dhcp_missing_subnet__m__host_name-dhcp_server__host_name_2-pc_1_1_1_1__subnet-10.1.1.0__t01"
    session_dir = tmp_path / "trials" / case_key
    session_dir.mkdir(parents=True)
    sid = "20260101-120000-a-ccddee"
    session = _SandboxSession(
        session_id=case_key,
        agent_session_id=sid,
        session_dir=str(session_dir),
        task_description="diagnose",
        scenario_name=scenario,
        backend="kathara",
    )
    metadata = {
        **vars(session),
        "status": "running",
        "problem_names": ["dhcp_missing_subnet", "link_down"],
        "failure_domain": "link_interface",
    }
    (session_dir / "run.json").write_text(json.dumps(metadata))
    (session_dir / "ground_truth.json").write_text("secret")
    submission = session_dir / "submission.json"
    if submitted:
        submission.write_text(json.dumps(_HOST_SUBMISSION))

    with patch.object(session, "deployment", wraps=session.deployment) as projection:
        task = SandboxManager(_sbx_config()).build_task(
            session=session,
            task_description=session.task_description,
            spec=get_agent_spec(agent),
            model=model,
            max_steps=5,
            reasoning_effort=None,
            max_tokens=8192,
            llm_provider=provider,
            mcp_gateway_agent_url="http://host.docker.internal:9999",
            stream_output=False,
        )
    projection.assert_called_once_with()
    workspace = prepare_workspace(
        session_dir=session_dir,
        task_json=task.to_json(),
        runtime_env={},
        enable_skills=False,
        agent_session_id=sid,
    )
    root = workspace.workspace_dir
    assert root == opaque_agent_workspace_dir(sid)
    assert not (root / "ground_truth.json").exists()
    assert not (root / "run.json").exists()
    text = workspace.task_path.read_text()
    assert text == task.to_json()
    payload = json.loads(text)
    assert payload["session_id"] == sid
    assert payload["max_tokens"] == 8192
    classes = {
        "sdk.codex_sdk": "agent.sdk.codex_sdk.agent:CodexSdkAgent",
        "sdk.claude_sdk": "agent.sdk.claude_sdk.agent:ClaudeSdkAgent",
    }
    assert payload["agent_class"] == classes[agent]
    assert payload["mcp_servers"]
    assert all(
        server["headers"]["X-Session-Id"] == sid
        for server in payload["mcp_servers"].values()
    )
    for hidden in (
        "nika",
        "session_dir",
        str(session_dir),
        "ground_truth",
        "submission_context",
        "fault_ontology",
    ):
        assert hidden not in text.lower()
    assert "resources" not in payload
    for hidden in ("dhcp_missing", "host_name-dhcp_server", case_key):
        assert hidden not in str(root) and hidden not in sanitize_sandbox_name(sid)
    assert "campus_lan" not in sanitize_sandbox_name(sid)

    _plant_artifacts(root, submitted=submitted, trace="line\n")
    sdk = root / "codex_sdk_workspace"
    sdk.mkdir()
    (sdk / "keep.txt").write_text("ok")
    collect_artifacts(workspace)
    cleanup_workspace(workspace)

    _check_collected(session, root, submitted=submitted)
    assert json.loads((session_dir / "run.json").read_text()) == metadata
    assert not (session_dir / sdk.name).exists()


def test_workspace_preparation_respects_existing_owners(tmp_path, workspace_root):
    root = workspace_root
    owner = root / "active"
    owner.mkdir(parents=True)
    (owner / "trace").write_text("owned")
    (root / "linked").symlink_to(owner)

    registrations = []

    def create(sid, env):
        def register(identity):
            assert not any((root / sid).iterdir())
            registrations.append(sid)

        return prepare_workspace(
            session_dir=tmp_path,
            task_json="{}",
            runtime_env=env,
            agent_session_id=sid,
            enable_skills=False,
            register=register,
        )

    for sid in ("active", "linked"):
        with pytest.raises(FileExistsError):
            create(sid, {})
    with pytest.raises(ValueError):
        create("../outside", {})
    assert (owner / "trace").read_text() == "owned"
    assert (root / "linked").is_symlink()
    with pytest.raises(TypeError):
        create("fresh", {"invalid": object()})
    assert registrations == ["fresh"]
    assert not (root / "fresh").exists()

    previous = create("reused", {})
    mirror = trace_mirror(previous)
    previous.workspace_dir.rename(root / "previous")
    replacement = create("reused", {})
    replacement.task_path.write_text("owned by a new agent")
    (replacement.workspace_dir / "messages.jsonl").write_text(
        '{"phase":"diagnosis","event":"tool_start"}\n'
    )
    mirror.stop()
    assert not (tmp_path / "messages.jsonl").exists()
    collect_artifacts(previous)
    cleanup_workspace(previous)
    assert (tmp_path / "sandbox_manifest.json").read_text() == "{}"
    assert replacement.task_path.read_text() == "owned by a new agent"
    cleanup_workspace(replacement)


@pytest.fixture
def session(tmp_path, workspace_root):
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    return _SandboxSession(
        session_id="sess-collect",
        update_session=MagicMock(),
        agent_session_id="20260101-120000-a-cceeaa",
        session_dir=str(session_dir),
        task_description="diagnose",
        scenario_name="simple_bgp",
        backend="kathara",
    )


def _open(manager, session):
    return manager.open_session(
        session=session,
        task_description=session.task_description,
        agent_type="cli.codex",
        model="gpt-5-mini",
        max_steps=10,
        reasoning_effort=None,
        max_tokens=8192,
        llm_provider="openai",
        mcp_gateway_agent_url="http://host.docker.internal:12345",
        gateway_port=12345,
        stream_output=False,
    )


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["normal", "policy-error"])
def test_open_session_collects_only_host_artifacts(
    session, cleanup_fails, request
) -> None:
    from nika.mcp.gateway.session_registry import (
        get_session,
        register_session,
        unregister_session,
    )

    session_dir = Path(session.session_dir)
    submission = session_dir / "submission.json"
    if not cleanup_fails:
        submission.write_text(json.dumps(_HOST_SUBMISSION), encoding="utf-8")
    manager = SandboxManager(_sbx_config(keep_container=False))
    register_session(
        session.session_id,
        agent_session_id=session.agent_session_id,
        scenario_name=session.scenario_name,
    )
    request.addfinalizer(lambda: unregister_session(session.session_id))
    token = get_session(session.agent_session_id).access_token
    with (
        patch.multiple(
            sbx_backend,
            sbx_available=MagicMock(return_value=True),
            ensure_sbx_proxy_config=DEFAULT,
            ensure_sbx_ready=DEFAULT,
            require_sbx_authenticated=DEFAULT,
            start_model_proxy=MagicMock(
                return_value=(41000, {"OPENAI_API_KEY": "proxy-token-test"})
            ),
            run_sbx_checked=DEFAULT,
            run_sbx_optional=DEFAULT,
            stage_wheels=DEFAULT,
            install_agent_packages_in_sandbox=DEFAULT,
            allow_mcp_gateway=DEFAULT,
            deny_mcp_gateway=MagicMock(
                side_effect=OSError("policy cleanup failed") if cleanup_fails else None
            ),
        ),
        patch(
            "nika.agents.sandbox.sbx.policy.run_sbx_checked",
            return_value=SimpleNamespace(stdout='{"rules": []}'),
        ),
        patch("nika.agents.sandbox.sbx.policy.run_sbx_optional"),
        patch("nika.agents.sandbox.manager.log_event"),
        pytest.raises(OSError, match="policy cleanup failed")
        if cleanup_fails
        else nullcontext(),
        _open(manager, session) as sbx_session,
    ):
        registration = session.update_session.call_args.kwargs
        assert registration["sandbox_backend"] == "sbx"
        assert registration["sandbox_workspace_id"]
        root = sbx_session.workspace_dir
        assert token in (root / "task.json").read_text()
        _plant_artifacts(root, submitted=not cleanup_fails, trace="message\n")

    assert not (session_dir / ".sandbox_run").exists()
    manifest = _check_collected(session, root, submitted=not cleanup_fails)
    assert token not in json.dumps(manifest)


def test_e2b_refuses_a_sandbox_with_internet_access(tmp_path) -> None:
    from nika.agents.sandbox.e2b.backend import E2bBackend

    backend = E2bBackend(_sbx_config())
    with patch.object(
        backend, "_run_checked", side_effect=RuntimeError("reached example.com")
    ):
        with pytest.raises(RuntimeError, match="does not enforce egress"):
            backend._check_no_egress()
    with patch.object(backend, "_run_checked", return_value=""):
        backend._check_no_egress()


@pytest.mark.parametrize("failure", ["staging", "start", "trace", "manifest"])
def test_sandbox_releases_owned_resources_on_failure(session, failure):
    session_dir = Path(session.session_dir)
    backend = MagicMock()
    backend.prepare_host.return_value = {}
    backend.sandbox_gateway_url.return_value = "http://localhost"
    backend.workspace_path.side_effect = str
    backend.create.return_value = "sandbox"
    manager = SandboxManager(
        _sbx_config(keep_container=failure == "staging"), backend=backend
    )
    if failure == "staging":
        backend.stage_workspace.side_effect = OSError("staging failed")
    with (
        patch("nika.agents.sandbox.manager.log_event"),
        patch("threading.Thread.start", side_effect=RuntimeError("cannot start thread"))
        if failure == "start"
        else nullcontext(),
        {
            "staging": pytest.raises(OSError, match="staging failed"),
            "start": pytest.raises(RuntimeError, match="cannot start thread"),
            "trace": pytest.raises(IsADirectoryError),
            "manifest": pytest.raises(IsADirectoryError),
        }[failure],
        _open(manager, session) as sandbox,
    ):
        if failure == "trace":
            (session_dir / "messages.jsonl").mkdir()
            (sandbox.workspace_dir / "messages.jsonl").write_text(
                '{"phase":"diagnosis","event":"tool_start"}\n'
            )
        else:
            (session_dir / "sandbox_manifest.json").mkdir()
    backend.release_host.assert_called_once()
    assert not opaque_agent_workspace_dir(session.agent_session_id).exists()
    if failure == "staging":
        backend.create.assert_not_called()
    else:
        backend.revoke_gateway.assert_called_once()
        backend.remove.assert_called_once_with("sandbox")


@pytest.mark.parametrize("status", [400, 401, 503, 404])
def test_messages_route_probe_only_rejects_missing_route(status: int) -> None:
    missing = status == 404
    response = SimpleNamespace(status_code=status)
    with (
        patch(
            "nika.agents.sandbox.model_proxy.httpx.post", return_value=response
        ) as post,
        pytest.raises(RuntimeError, match="no Anthropic Messages route")
        if missing
        else nullcontext(),
    ):
        require_anthropic_messages_route(
            "http://ollama:11434/" if missing else "http://ollama:11434"
        )
    assert post.call_args.args[0] == "http://ollama:11434/v1/messages"


@pytest.mark.parametrize(
    "running", [False, True], ids=["unavailable", "already-running"]
)
def test_proxy_setup_warns_without_stopping_shared_daemon(tmp_path, running):
    from nika.agents.sandbox.sbx import proxy

    with (
        patch.dict(os.environ, HOME=str(tmp_path)),
        patch.object(proxy, "_applied_proxy", None),
        patch.object(proxy, "sbx_available", return_value=True),
        patch.object(proxy, "sbx_daemon_running", return_value=running),
        patch.object(proxy, "_daemon_proxy_matches", return_value=False),
        patch.object(proxy.time, "sleep"),
        patch.object(proxy.subprocess, "run") as run,
        patch.object(proxy.subprocess, "Popen") as popen,
        patch.object(proxy.logger, "warning") as warning,
    ):
        ensure_sbx_proxy_config(None)
        run.assert_not_called()
        popen.assert_not_called()
        ensure_sbx_proxy_config("http://proxy.test:8080")
    if running:
        popen.assert_not_called()
    else:
        popen.assert_called_once()
        assert popen.call_args.args[0] == ["sbx", "daemon", "start"]
    warning.assert_called_once()
    assert not any(
        call.args and call.args[0][:3] == ["sbx", "daemon", "stop"]
        for call in run.call_args_list
    )


def test_sbx_process_env_respects_existing_https_proxy() -> None:
    proxy = "http://proxy.test:8080"
    env = sbx_process_env({}, upstream_proxy=proxy)
    assert (
        env["HTTPS_PROXY"]
        == env["HTTP_PROXY"]
        == env["DOCKER_SANDBOXES_PROXY"]
        == proxy
    )
    assert "host.docker.internal" in env["NO_PROXY"]

    env = sbx_process_env({"HTTPS_PROXY": "http://already:9"}, upstream_proxy=proxy)
    assert env["HTTPS_PROXY"] == "http://already:9"
    assert env["DOCKER_SANDBOXES_PROXY"] == proxy
    assert "HTTP_PROXY" not in env


def test_run_sbx_passes_host_proxy_env() -> None:
    from nika.run_config.schema import RunConfig

    set_run_config(
        RunConfig.model_validate(
            {"nika": {"sandbox": {"upstream_proxy": "http://proxy.test:8080"}}}
        )
    )
    assert resolve_sbx_upstream_proxy() == "http://proxy.test:8080"
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("nika.agents.sandbox.sbx.client.sbx_available", return_value=True),
        patch("nika.agents.sandbox.sbx.client.subprocess.run") as run,
    ):
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        run_sbx(["ls"], check=False)
    env = run.call_args.kwargs["env"]
    assert env["HTTPS_PROXY"] == "http://proxy.test:8080"
    assert env["DOCKER_SANDBOXES_PROXY"] == "http://proxy.test:8080"


def test_running_daemon_socket_avoids_sbx_commands(tmp_path, monkeypatch) -> None:
    from nika.agents.sandbox.sbx import proxy

    socket_path = tmp_path / ".local/state/sandboxes/sandboxes/sandboxd/sandboxd.sock"
    socket_path.parent.mkdir(parents=True)
    socket_path.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with (
        patch.object(proxy.socket, "socket") as socket,
        patch.object(proxy.subprocess, "run") as run,
    ):
        assert sbx_daemon_running() is True
        ensure_sbx_daemon()
        assert (
            socket.return_value.connect.call_args_list == [call(str(socket_path))] * 2
        )
        assert socket.return_value.close.call_count == 2
    run.assert_not_called()


def test_require_sbx_authenticated_fails_with_actionable_message() -> None:
    with (
        patch("nika.agents.sandbox.sbx.client.sbx_authenticated", return_value=False),
        pytest.raises(RuntimeError, match=r"sbx login.*upstream proxy"),
    ):
        require_sbx_authenticated()


def test_run_sbx_checked_retries_hub_token_error() -> None:
    fail = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr=(
            "ERROR: token is unverifiable: error while executing keyfunc: "
            'Get "https://login.docker.com/.well-known/jwks.json": '
            "context deadline exceeded\n"
        ),
    )
    ok = SimpleNamespace(returncode=0, stdout="created", stderr="")
    with (
        patch("nika.agents.sandbox.sbx.client.sbx_available", return_value=True),
        patch(
            "nika.agents.sandbox.sbx.client.subprocess.run", side_effect=[fail, ok]
        ) as run,
        patch("nika.agents.sandbox.sbx.client.time.sleep") as sleep,
        patch.dict(os.environ, {}, clear=True),
    ):
        result = run_sbx_checked(["create", "--name", "nika-test", "claude", "/tmp"])
    assert result.returncode == 0
    assert run.call_count == 2
    sleep.assert_called_once_with(2.0)
