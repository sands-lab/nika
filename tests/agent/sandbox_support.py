from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.sbx.backend import SbxBackend
from nika.agents.sandbox.sbx.client import (
    ensure_sbx_ready,
    run_sbx_checked,
    run_sbx_optional,
    sbx_authenticated,
    sbx_available,
)
from nika.agents.sandbox.sbx.policy import (
    allow_mcp_gateway,
    deny_mcp_gateway,
    sanitize_sandbox_name,
)
from nika.agents.sandbox.workspace import prepare_workspace
from nika.mcp.gateway.lifecycle import (
    mcp_gateway_for_session,
)
from nika.utils.session_store import SessionStore

SECURITY_PROBE_SCRIPT = Path(__file__).resolve().parent / "security_probe.sh"


def docker_available() -> bool:
    return shutil.which("docker") is not None


def sandbox_runtime_available() -> bool:
    return sbx_available() and sbx_authenticated()


def e2b_runtime_available() -> bool:
    """True when the e2b backend has an SDK and an API key to reach a service."""
    try:
        import e2b  # noqa: F401
    except ImportError:
        return False
    from nika.agents.sandbox.e2b.backend import _api_key

    return bool(_api_key(resolve_sandbox_config().env_file))


def sandbox_backend_available(backend: str) -> bool:
    if backend == "e2b":
        return e2b_runtime_available()
    return sandbox_runtime_available()


def sandbox_provider_credential_available(
    provider: str, *, backend: str = "sbx"
) -> bool:
    """Require the selected provider's key, or NIKA's subscription login.

    Every runtime reaches models through NIKA's model proxy, which uses the
    host login (see ``nika.agents.sandbox.subscription``). The ``custom`` test
    provider needs its endpoint (``NIKA_TEST_CUSTOM_BASE_URL``).
    """
    from nika.agents.provider_env import has_provider_credentials
    from nika.agents.sandbox.config import load_sandbox_env_values
    from nika.agents.sandbox.subscription import CodexLogin, claude_oauth_token
    from tests.support.integration_pipeline import live_custom_base_url

    if provider == "custom":
        return bool(live_custom_base_url())
    if has_provider_credentials(provider):
        return True
    if provider == "anthropic":
        env_file = resolve_sandbox_config().env_file
        return bool(claude_oauth_token(load_sandbox_env_values(env_file)))
    return provider == "openai" and CodexLogin.load() is not None


def assert_sandbox_artifacts(session_dir: Path, agent_type: str) -> str:
    """Check the saved manifest and confirm that the sandbox left no credentials."""
    from nika.agents.registry import get_agent_spec

    manifest = session_dir / "sandbox_manifest.json"
    assert manifest.is_file(), f"missing sandbox manifest under {session_dir}"
    text = manifest.read_text(encoding="utf-8")
    expected = get_agent_spec(agent_type).class_path
    assert json.loads(text)["agent_class"] == expected, (
        f"expected {expected} in {manifest}"
    )
    for key in ("ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        assert key not in text, f"{key} leaked into {manifest}"
    for name in (
        ".sandbox_run",
        "codex_workspace",
        "claude_workspace",
        "opencode_workspace",
        "dsh_workspace",
        "codex_sdk_workspace",
        "claude_sdk_workspace",
    ):
        assert not (session_dir / name).exists(), (
            f"leftover workspace: {session_dir / name}"
        )
    for path in session_dir.rglob("*"):
        assert path.name not in {"auth.json", ".credentials.json", ".host_auth"}, (
            f"credential file leaked into results: {path}"
        )
    return text


def run_security_probe_with_gateway(session_id: str = "sandbox-security-test") -> None:
    """Start a gateway and verify native sbx sandbox probes against it."""
    if not sandbox_runtime_available():
        raise RuntimeError("sbx is required for security probe")
    if not SECURITY_PROBE_SCRIPT.is_file():
        raise FileNotFoundError(f"Missing probe script: {SECURITY_PROBE_SCRIPT}")

    ensure_sbx_ready()

    from nika.utils.agent_session_id import make_agent_session_id

    agent_id = make_agent_session_id()
    sandbox_name = sanitize_sandbox_name(agent_id)
    agent_host = SbxBackend.gateway_agent_host
    agent_type = "cli.codex"
    sbx_agent = "shell"

    with tempfile.TemporaryDirectory() as tmp:
        session_dir = Path(tmp) / "session"
        session_dir.mkdir()
        ground_truth = session_dir / "ground_truth.json"
        ground_truth.write_text('{"hidden": true}', encoding="utf-8")
        (session_dir / "run.json").write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "agent_session_id": agent_id,
                    "scenario_name": "simple_bgp",
                    "backend": "kathara",
                    "status": "running",
                    "problem_names": ["link_down"],
                    "failure_domain": "link_interface",
                }
            ),
            encoding="utf-8",
        )
        host_probe = Path(tmp) / "host_secret_probe.txt"
        host_probe.write_text("host-only", encoding="utf-8")

        manifest = {
            "session_id": agent_id,
            "session_dir": str(session_dir),
            "agent_type": agent_type,
            "model": "gpt-5.4-mini",
            "task_description": "probe",
            "mcp_gateway_agent_url": "",
            "backend": "kathara",
        }
        workspace = prepare_workspace(
            session_dir=session_dir,
            task_json=json.dumps(manifest),
            runtime_env={},
            agent_session_id=agent_id,
            enable_skills=False,
            workspace_dir=Path(tmp) / "agent_workspace",
        )
        probe_in_workspace = workspace.workspace_dir / "security_probe.sh"
        shutil.copy(SECURITY_PROBE_SCRIPT, probe_in_workspace)
        probe_in_workspace.chmod(0o755)

        # mcp_gateway_for_session reads session_dir / node roles from SessionStore.
        store = SessionStore()
        store.create_session(
            {
                "session_id": session_id,
                "agent_session_id": agent_id,
                "lab_name": f"security-probe-{session_id}",
                "scenario_name": "simple_bgp",
                "scenario_topo_size": None,
                "scenario_params": {},
                "session_dir": str(session_dir),
                "status": "running",
                "backend": "kathara",
            }
        )
        try:
            with mcp_gateway_for_session(
                session_id,
                scenario_name="simple_bgp",
                sandbox=True,
                sandbox_agent_host=agent_host,
                backend="kathara",
            ) as gateway_manager:
                gateway_url = gateway_manager.agent_url
                assert gateway_url
                manifest["mcp_gateway_agent_url"] = gateway_url
                workspace.task_path.write_text(
                    json.dumps(manifest, indent=2),
                    encoding="utf-8",
                )

                run_sbx_optional(["rm", "--force", sandbox_name])
                try:
                    create_cmd = SbxBackend(
                        resolve_sandbox_config()
                    ).build_create_command(
                        sandbox_name=sandbox_name,
                        sbx_agent=sbx_agent,
                        workspace_dir=workspace.workspace_dir,
                    )
                    run_sbx_checked(create_cmd)
                    allow_mcp_gateway(
                        sandbox_name=sandbox_name, port=gateway_manager.port
                    )

                    env_prefix = (
                        f"NIKA_SBX_NATIVE=1 "
                        f"NIKA_MCP_GATEWAY_AGENT_URL={gateway_url} "
                        f"NIKA_SANDBOX_PROBE_FILE={host_probe} "
                        f"NIKA_SANDBOX_GROUND_TRUTH={ground_truth}"
                    )
                    result = subprocess.run(
                        [
                            "sbx",
                            "exec",
                            sandbox_name,
                            "bash",
                            "-lc",
                            f"cd {workspace.workspace_dir} && {env_prefix} bash ./security_probe.sh",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if result.returncode != 0:
                        raise AssertionError(
                            f"Security probe failed (code {result.returncode}):\n"
                            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                        )
                finally:
                    deny_mcp_gateway(
                        sandbox_name=sandbox_name, port=gateway_manager.port
                    )
                    run_sbx_optional(["rm", "--force", sandbox_name])
        finally:
            store.delete_session(session_id)


def run_cross_sandbox_isolation_probe() -> None:
    """Prove a sandbox can only reach its allowed MCP gateway port.

    Starts two lightweight host listeners on distinct ports, creates one sbx
    microVM, allows only the first port, then checks from inside the VM that
    the allowed port succeeds and the peer port is blocked by network policy.
    Finally revokes the allowed port and checks that it is blocked too.
    """
    if not sandbox_runtime_available():
        raise RuntimeError("sbx is required for cross-sandbox isolation probe")

    ensure_sbx_ready()
    agent_host = SbxBackend.gateway_agent_host
    session_id = "sandbox-iso-probe"
    sandbox_name = sanitize_sandbox_name(session_id)

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    servers: list[ThreadingHTTPServer] = []
    ports: list[int] = []
    try:
        for _ in range(2):
            server = ThreadingHTTPServer(("0.0.0.0", 0), _HealthHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            servers.append(server)
            ports.append(int(server.server_address[1]))
        own_port, peer_port = ports
        assert own_port != peer_port

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / session_id
            session_dir.mkdir()
            workspace = prepare_workspace(
                session_dir=session_dir,
                task_json=json.dumps(
                    {"session_id": session_id, "task_description": "isolation-probe"}
                ),
                runtime_env={},
                agent_session_id=session_id,
                enable_skills=False,
                workspace_dir=Path(tmp) / "agent_workspace",
            )

            run_sbx_optional(["rm", "--force", sandbox_name])
            try:
                run_sbx_checked(
                    SbxBackend(resolve_sandbox_config()).build_create_command(
                        sandbox_name=sandbox_name,
                        sbx_agent="shell",
                        workspace_dir=workspace.workspace_dir,
                    )
                )
                allow_mcp_gateway(sandbox_name=sandbox_name, port=own_port)

                # The peer server must answer on the host, so a non-200 inside
                # the sandbox can only come from the network policy.
                direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with direct.open(f"http://127.0.0.1:{peer_port}/", timeout=5) as resp:
                    assert resp.status == 200

                own_url = f"http://{agent_host}:{own_port}/"
                peer_url = f"http://{agent_host}:{peer_port}/"
                inner = (
                    "set -e; "
                    f"curl -sf --connect-timeout 3 --max-time 5 '{own_url}' "
                    f">/dev/null; "
                    f"peer_code=$(curl -s -o /tmp/nika_peer_body "
                    f"--connect-timeout 3 --max-time 5 "
                    f"-w '%{{http_code}}' '{peer_url}' || true); "
                    "peer_body=$(cat /tmp/nika_peer_body 2>/dev/null || true); "
                    'echo "peer_http=$peer_code"; '
                    'echo "peer_body=$peer_body"; '
                    'test "$peer_code" != "200"'
                )
                result = subprocess.run(
                    ["sbx", "exec", sandbox_name, "bash", "-lc", inner],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=90,
                )
                if result.returncode != 0:
                    raise AssertionError(
                        f"MCP gateway port isolation failed for {sandbox_name} "
                        f"(own={own_port} peer={peer_port}):\n"
                        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                    )

                deny_mcp_gateway(sandbox_name=sandbox_name, port=own_port)
                revoked = subprocess.run(
                    [
                        "sbx",
                        "exec",
                        sandbox_name,
                        "bash",
                        "-lc",
                        "curl -s -o /dev/null --connect-timeout 3 --max-time 5 "
                        f"-w '%{{http_code}}' '{own_url}' || true",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=90,
                )
                if revoked.stdout.strip() == "200":
                    raise AssertionError(
                        f"Revoked MCP gateway port {own_port} is still reachable "
                        f"from {sandbox_name}"
                    )
            finally:
                # Removing the sandbox drops its network policy; avoid a separate
                # deny which can hang against a stopped/partial sandbox.
                run_sbx_optional(["rm", "--force", sandbox_name])
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
