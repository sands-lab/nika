"""Run troubleshooting agents inside a sandbox runtime.

Runtime-specific work (creating the sandbox, credentials, network access,
command execution) goes through :class:`~nika.agents.sandbox.backend.SandboxBackend`.

The agent sees only its workspace: ``task.json`` (:class:`agent.runtime.task.Task`),
its code, and the standard model client variables. It runs one phase per
process (``python -m agent.runtime <phase>``); the host freezes the diagnosis
report and advances the MCP gateway in between.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import shutil
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from agent.protocols import DIAGNOSIS, SUBMISSION
from agent.runtime.contract import (
    ENV_WORKSPACE,
    MESSAGES_FILENAME,
    REPORT_FILENAME,
    SUBMISSION_CONTEXT_FILENAME,
    TASK_FILENAME,
    DiagnosisReport,
)
from agent.runtime.task import LlmClientSettings, Task
from nika.agents.pipeline import (
    AgentPipeline,
    AgentTimeoutError,
    ReportMapperProtocol,
    run_with_timeout,
)
from nika.agents.registry import AgentSpec, get_agent_spec
from nika.agents.sandbox.backend import SandboxBackend, SandboxLocation, get_backend
from nika.agents.sandbox.config import SandboxConfig
from nika.agents.sandbox.env import format_env_for_log
from nika.agents.sandbox.mcp_manifest import build_sandbox_mcp_servers
from nika.agents.sandbox.model_calls import MODEL_CALLS_FILENAME, ModelCallLog
from nika.agents.sandbox.wheels import runner_path_prefix
from nika.agents.sandbox.workspace import (
    TraceMirror,
    cleanup_workspace,
    collect_artifacts,
    opaque_agent_workspace_dir,
    prepare_workspace,
    read_workspace_text,
    trace_mirror,
    write_workspace_text,
)
from nika.run_config.loader import get_run_config
from nika.utils.agent_session_id import resolve_agent_session_id
from nika.utils.logger import elapsed_ms, log_event
from nika.utils.session import AgentRecord
from nika.utils.traces import TraceLogger

if TYPE_CHECKING:
    from nika.execution.schedule import SessionScheduler
    from nika.remote.schedule import RemoteSessionScheduler

logger = logging.getLogger(__name__)

# Agent code in the workspace (``<workspace>/agent``, ``<workspace>/project``).
AGENT_PACKAGE_DIRNAME = "agent"
AGENT_PROJECT_DIRNAME = "project"
_RUNNER_PID_FILE = "/tmp/agent-runner.pid"
# SIGKILL the runner recorded in _RUNNER_PID_FILE and all its descendants.
_KILL_RUNNER_TREE = (
    "python3 - <<'EOF'\n"
    "import os, signal\n"
    f"root = int(open({_RUNNER_PID_FILE!r}).read())\n"
    "children = {}\n"
    "for pid in filter(str.isdigit, os.listdir('/proc')):\n"
    "    try:\n"
    "        stat = open(f'/proc/{pid}/stat').read()\n"
    "    except OSError:\n"
    "        continue\n"
    "    ppid = int(stat.rsplit(')', 1)[1].split()[1])\n"
    "    children.setdefault(ppid, []).append(int(pid))\n"
    "tree, todo = [], [root]\n"
    "while todo:\n"
    "    pid = todo.pop()\n"
    "    tree.append(pid)\n"
    "    todo += children.get(pid, [])\n"
    "for pid in tree:\n"
    "    try:\n"
    "        os.kill(pid, signal.SIGKILL)\n"
    "    except OSError:\n"
    "        pass\n"
    "EOF"
)


@dataclass
class SandboxRunResult:
    returncode: int
    sandbox_name: str


@dataclass
class SandboxSession:
    # Backend sandbox id (the sbx sandbox name for Docker Sandboxes).
    sandbox_name: str
    workspace_dir: Path
    gateway_port: int
    agent_session_id: str = ""
    trace_mirror: TraceMirror | None = None
    # Host record of the agent's model calls; enforces the LLM request budget.
    call_log: ModelCallLog | None = None
    # Shell prefix that selects the agent's Python (its venv, if it has one).
    python_prefix: str = ""


def _run_settings() -> tuple[LlmClientSettings, float, bool]:
    """``(llm client, MCP read timeout, skills)`` from the run config.

    The agent's client also carries ``agent.temperature``/``top_p``/``seed``.
    """
    from nika.agents.provider_env import host_llm_client
    from nika.run_config.loader import get_run_config

    config = get_run_config()
    return (
        replace(host_llm_client(), **config.agent.sampling_params()),
        float(config.nika.mcp.read_timeout_sec),
        bool(config.agent.enable_skills),
    )


class SandboxManager:
    """Create a sandbox per session and run an agent in it."""

    def __init__(
        self, config: SandboxConfig, backend: SandboxBackend | None = None
    ) -> None:
        self.config = config
        self.backend = backend if backend is not None else get_backend(config)

    def build_task(
        self,
        *,
        session: AgentRecord,
        task_description: str,
        spec: AgentSpec,
        model: str,
        max_steps: int | None,
        reasoning_effort: str | None,
        max_tokens: int | None,
        llm_provider: str | None,
        mcp_gateway_agent_url: str,
        stream_output: bool,
    ) -> Task:
        """The agent's task: run settings and the session's MCP servers.

        It names no host path: the host ``session_dir`` is a filesystem
        shortcut to ``ground_truth.json`` and other host-only artifacts, and
        ``session_id`` is the opaque agent handle only.
        """
        scenario_name = getattr(session, "scenario_name", "") or ""
        agent_sid = resolve_agent_session_id(session)
        llm, mcp_read_timeout, enable_skills = _run_settings()
        return Task(
            session_id=agent_sid,
            agent_class=spec.class_path,
            task_description=task_description,
            # Bake the session-specific gateway URL into the workspace.
            # Parallel trials share the host process environment, so resolving
            # it later from NIKA_MCP_GATEWAY_* can pick up a sibling's value.
            mcp_servers=build_sandbox_mcp_servers(
                agent_session_id=agent_sid,
                deployment=session.deployment(),
                gateway_agent_url=mcp_gateway_agent_url.rstrip("/"),
            ),
            model=model,
            llm_provider=llm_provider,
            max_steps=max_steps if max_steps is not None else 20,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            stream_output=stream_output,
            scenario_name=scenario_name,
            llm=llm,
            mcp_read_timeout_sec=mcp_read_timeout,
            enable_skills=enable_skills,
        )

    @staticmethod
    def _import_roots(spec: AgentSpec) -> list[str]:
        """Workspace directories on the agent's ``PYTHONPATH``."""
        return [""] + ([AGENT_PROJECT_DIRNAME] if spec.import_root else [])

    @staticmethod
    def _bundle_agent_sources(workspace_dir: Path, spec: AgentSpec) -> None:
        """Copy the agent package and an added agent's project into the workspace."""
        import agent

        shutil.copytree(
            Path(agent.__file__).resolve().parent,
            workspace_dir / AGENT_PACKAGE_DIRNAME,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
        )
        if spec.import_root:
            from nika.agents.plugins import ignore_project_files

            shutil.copytree(
                spec.import_root,
                workspace_dir / AGENT_PROJECT_DIRNAME,
                ignore=ignore_project_files,
                symlinks=True,
            )

    def _runtime_env(
        self,
        *,
        spec: AgentSpec,
        model: str,
        llm_provider: str | None,
        credential_env: dict[str, str],
        sandbox_workspace: str,
    ) -> dict[str, str]:
        """Variables of the agent process (see :mod:`agent.runtime.__main__`)."""
        env = {
            ENV_WORKSPACE: sandbox_workspace,
            "PYTHONPATH": ":".join(
                f"{sandbox_workspace}/{root}".rstrip("/")
                for root in self._import_roots(spec)
            ),
        }
        if spec.claude_init_timeout_ms is not None:
            env["CLAUDE_CODE_STREAM_CLOSE_TIMEOUT"] = str(spec.claude_init_timeout_ms)
        if llm_provider == "custom" and spec.client_family(llm_provider) == "anthropic":
            from nika.agents.provider_env import custom_model_claude_env

            env.update(custom_model_claude_env(model))
        if llm_provider == "custom" and spec.codex_custom_context:
            from nika.agents.provider_env import custom_model_context_window

            if window := custom_model_context_window(model):
                env["MODEL_CONTEXT_WINDOW"] = str(window)
        env.update(credential_env)
        return env

    @contextmanager
    def open_session(
        self,
        *,
        session: AgentRecord,
        task_description: str,
        agent_type: str,
        model: str,
        max_steps: int | None,
        reasoning_effort: str | None,
        max_tokens: int | None,
        llm_provider: str | None,
        mcp_gateway_agent_url: str,
        gateway_port: int,
        stream_output: bool,
    ) -> Iterator[SandboxSession]:
        agent_sid = resolve_agent_session_id(session)
        backend = self.backend
        backend.ensure_available()
        spec = get_agent_spec(agent_type)
        session_dir = Path(session.session_dir).resolve()

        with ExitStack() as cleanup:
            cleanup.callback(backend.release_host)
            call_log = ModelCallLog(
                session_dir / MODEL_CALLS_FILENAME,
                max_requests=max_steps if max_steps is not None else 20,
                expected_model=model if get_run_config().agent.fixed_model else None,
            )
            credential_env = backend.prepare_host(
                agent_type=agent_type, llm_provider=llm_provider, call_log=call_log
            )
            sandbox_gateway_url = backend.sandbox_gateway_url(
                port=gateway_port, gateway_url=mcp_gateway_agent_url
            )
            task = self.build_task(
                session=session,
                task_description=task_description,
                spec=spec,
                model=model,
                max_steps=max_steps,
                reasoning_effort=reasoning_effort,
                max_tokens=max_tokens,
                llm_provider=llm_provider,
                mcp_gateway_agent_url=sandbox_gateway_url,
                stream_output=stream_output,
            )

            # Workspace path is chosen first so PYTHONPATH matches the path the
            # sandbox sees.
            workspace_path = opaque_agent_workspace_dir(agent_sid)
            runtime_env = self._runtime_env(
                spec=spec,
                model=model,
                llm_provider=llm_provider,
                credential_env=credential_env,
                sandbox_workspace=backend.workspace_path(workspace_path),
            )

            def register_workspace(identity: str | None) -> None:
                # A conflicting launch must never redirect cleanup of a kept sandbox.
                fields: SandboxLocation = {
                    "sandbox_url": None,
                    "sandbox_domain": None,
                }
                fields.update(backend.session_fields(self.config))
                session.update_session(
                    sandbox_workspace_id=identity,
                    sandbox_backend=backend.name,
                    **fields,
                )

            workspace = prepare_workspace(
                session_dir=session_dir,
                task_json=task.to_json(),
                runtime_env=runtime_env,
                agent_session_id=agent_sid,
                enable_skills=task.enable_skills,
                workspace_dir=workspace_path,
                register=register_workspace,
            )
            lifetime_started: float | None = None
            sandbox_id: str | None = None

            def finish_workspace() -> None:
                # A kept sandbox may still need its bind mount after a failed
                # create. Before create, there is never a sandbox to keep.
                if lifetime_started is None or not self.config.keep_container:
                    cleanup_workspace(workspace)
                else:
                    workspace.close()
                if lifetime_started is not None:
                    log_event(
                        "sandbox_end",
                        f"{backend.name} sandbox finished for session {session.session_id}",
                        session_id=session.session_id,
                        agent_type=agent_type,
                        sandbox_backend=backend.name,
                        sandbox_name=sandbox_id or "",
                        duration_ms=elapsed_ms(lifetime_started),
                    )

            cleanup.callback(finish_workspace)
            self._bundle_agent_sources(workspace.workspace_dir, spec)
            mirror = trace_mirror(workspace)
            backend.stage_workspace(workspace.workspace_dir, agent_type=agent_type)

            lifetime_started = time.perf_counter()
            cleanup.callback(collect_artifacts, workspace)
            sandbox_id = backend.create(
                agent_session_id=agent_sid,
                agent_type=agent_type,
                workspace_dir=workspace.workspace_dir,
            )
            if not self.config.keep_container:
                cleanup.callback(backend.remove, sandbox_id)
            cleanup.callback(
                backend.revoke_gateway,
                sandbox_id,
                port=gateway_port,
                gateway_url=mcp_gateway_agent_url,
            )
            cleanup.callback(mirror.stop)
            backend.allow_gateway(
                sandbox_id, port=gateway_port, gateway_url=mcp_gateway_agent_url
            )
            log_event(
                "sandbox_start",
                f"Created {backend.name} sandbox {sandbox_id} "
                f"for session {session.session_id}",
                session_id=session.session_id,
                agent_session_id=agent_sid,
                agent_type=agent_type,
                sandbox_backend=backend.name,
                sandbox_name=sandbox_id,
                mcp_gateway=mcp_gateway_agent_url,
                env=format_env_for_log(runtime_env),
                duration_ms=elapsed_ms(lifetime_started),
                **backend.start_log_fields(),
            )
            # Runtimes without a shared workspace fetch the trace first.
            mirror.refresh = lambda sid=sandbox_id: backend.pull_files(
                sid, workspace.workspace_dir, [MESSAGES_FILENAME]
            )
            mirror.start()
            yield SandboxSession(
                sandbox_name=sandbox_id,
                workspace_dir=workspace.workspace_dir,
                gateway_port=gateway_port,
                agent_session_id=agent_sid,
                trace_mirror=mirror,
                call_log=call_log,
                python_prefix=runner_path_prefix(spec.requires_python),
            )

    def _kill_runner_tree(self, sandbox_name: str) -> None:
        """Kill the phase runner and every process it started in the sandbox.

        Killing the host side of the command stream does not reach processes
        the runner spawned (agent CLIs, sub-agents); left running, they would
        spend the next phase's budget.
        """
        try:
            killer = self.backend.exec_stream(sandbox_name, _KILL_RUNNER_TREE)
            for _ in killer.stdout or ():
                pass
            killer.wait()
        except Exception as exc:  # noqa: BLE001 - the stream kill still follows
            logger.warning("Could not stop the agent processes: %s", exc)

    def _run_step(
        self,
        *,
        sandbox_session: SandboxSession,
        phase: str,
        stream_output: bool,
        timeout_sec: float | None,
        budget_sec: int,
    ) -> bool:
        """Run one pipeline phase of the agent inside the sandbox.

        Returns ``True`` when the phase used up its LLM request budget: the
        model proxy refused a request, and the host stopped the agent.
        """
        workspace = self.backend.workspace_path(sandbox_session.workspace_dir)
        inner = (
            f"cd {shlex.quote(workspace)} && echo $$ > {_RUNNER_PID_FILE} && "
            f"{sandbox_session.python_prefix}PYTHONPATH={shlex.quote(workspace)} "
            f"exec python3 -m agent.runtime {phase}"
        )
        sandbox_name = sandbox_session.sandbox_name
        proc = self.backend.exec_stream(sandbox_name, inner)
        assert proc.stdout is not None
        call_log = sandbox_session.call_log
        capture_limit = 256 * 1024
        captured: deque[str] = deque()
        captured_size = 0
        truncated = False
        result: Future[int] = Future()

        def consume():
            nonlocal captured_size, truncated
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if result.cancelled():
                        return
                    if not line:
                        continue
                    captured.append(line)
                    captured_size += len(line)
                    while captured_size > capture_limit:
                        truncated = True
                        first = captured.popleft()
                        excess = captured_size - capture_limit
                        if len(first) > excess:
                            captured.appendleft(first[excess:])
                        captured_size -= min(len(first), excess)
                    if stream_output:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                code = proc.wait()
            except BaseException as error:  # noqa: BLE001 - Propagate stream errors and allow independent escalation.
                if result.set_running_or_notify_cancel():
                    result.set_exception(error)
            else:
                if result.set_running_or_notify_cancel():
                    result.set_result(code)

        def interrupt():
            try:
                proc.kill()
            except Exception:  # noqa: BLE001 - Propagate stream errors and allow independent escalation.
                logger.warning("Sandbox kill failed", exc_info=True)

        deadline = (
            None if timeout_sec is None else time.monotonic() + max(timeout_sec, 0)
        )
        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        while not result.done():
            remaining = None if deadline is None else deadline - time.monotonic()
            exhausted = call_log is not None and call_log.exhausted.is_set()
            if exhausted or (remaining is not None and remaining <= 0):
                result.cancel()
                killer = threading.Thread(target=interrupt, daemon=True)
                killer.start()
                killer.join(0.25)
                reader.join(0.25)
                if exhausted or reader.is_alive():
                    escalation = threading.Thread(
                        target=self._kill_runner_tree, args=(sandbox_name,), daemon=True
                    )
                    escalation.start()
                    escalation.join(0.5)
                if exhausted:
                    return True
                raise AgentTimeoutError(
                    f"agent run exceeded agent.timeout_sec ({budget_sec}s)"
                )
            reader.join(0.1 if remaining is None else min(0.1, remaining))
        returncode = result.result()
        if call_log is not None and call_log.exhausted.is_set():
            return True
        if returncode != 0:
            detail = "".join(captured).strip() or "(no output)"
            if truncated:
                detail = "[output truncated]\n" + detail
            raise RuntimeError(
                f"Agent runner ({phase}) exited with code {returncode}:\n{detail}"
            )
        return False

    def _run_in_sandbox(
        self,
        *,
        sandbox_session: SandboxSession,
        stream_output: bool,
        timeout_sec: int,
        session: AgentRecord,
        report_mapper: ReportMapperProtocol | None = None,
    ) -> None:
        """Keep phase control on the host and execute one worker per sandbox step."""
        pipeline = _SandboxPipeline(
            self, sandbox_session, session, stream_output, timeout_sec
        )
        # Keep the host's SIGINT handler. asyncio.run defers Ctrl+C until an
        # await yields, but a blocking sandbox step can run through submission
        # without yielding once.
        with asyncio.Runner() as runner:
            runner.get_loop().run_until_complete(
                pipeline.run(
                    session.session_id, sandbox_session.agent_session_id, report_mapper
                )
            )

    @staticmethod
    def _log_budget_stop(
        sandbox_session: SandboxSession, phase: str, session_dir: str
    ) -> TraceLogger:
        """Record in the host trace that the host stopped *phase* at its budget."""
        if sandbox_session.trace_mirror is not None:
            sandbox_session.trace_mirror.close_phase_on_host(phase)
        logger = TraceLogger(phase, session_dir)
        call_log = sandbox_session.call_log
        logger.log(
            "max_steps_reached",
            {
                "max_steps": call_log.max_requests if call_log else None,
                "enforced_by": "model_proxy",
            },
        )
        return logger

    def _budget_report(
        self, sandbox_session: SandboxSession, *, session_dir: str
    ) -> str:
        """Diagnosis report of a phase stopped at its LLM request budget.

        As for agents that stop themselves: the latest assistant text, from the
        host's own record of the model replies.
        """
        logger = self._log_budget_stop(sandbox_session, DIAGNOSIS, session_dir)
        call_log = sandbox_session.call_log
        text = call_log.last_text(DIAGNOSIS).strip() if call_log else ""
        if not text:
            logger.log_agent_error(
                "diagnosis phase used its whole LLM request budget "
                "without an assistant report"
            )
            raise RuntimeError(
                "ERROR: diagnosis phase reached max_steps without an assistant report"
            )
        logger.log_agent_done(report_length=len(text))
        return text

    def run(
        self,
        *,
        session: AgentRecord,
        task_description: str,
        agent_type: str,
        model: str,
        max_steps: int | None,
        timeout_sec: int,
        reasoning_effort: str | None,
        max_tokens: int | None,
        llm_provider: str | None,
        mcp_gateway_agent_url: str,
        gateway_port: int,
        stream_output: bool = True,
        report_mapper: ReportMapperProtocol | None = None,
        before_diagnosis: Callable[[], None] | None = None,
    ) -> SandboxRunResult:
        """Create a sandbox, run the agent, collect artifacts."""
        with self.open_session(
            session=session,
            task_description=task_description,
            agent_type=agent_type,
            model=model,
            max_steps=max_steps,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            llm_provider=llm_provider,
            mcp_gateway_agent_url=mcp_gateway_agent_url,
            gateway_port=gateway_port,
            stream_output=stream_output,
        ) as sandbox_session:
            if before_diagnosis is not None:
                before_diagnosis()
            self._run_in_sandbox(
                sandbox_session=sandbox_session,
                stream_output=stream_output,
                timeout_sec=timeout_sec,
                session=session,
                report_mapper=report_mapper,
            )

        return SandboxRunResult(returncode=0, sandbox_name=sandbox_session.sandbox_name)


@dataclass
class _SandboxPipeline(AgentPipeline):
    manager: SandboxManager
    sandbox: SandboxSession
    session: AgentRecord
    stream_output: bool
    timeout_sec: int

    def __post_init__(self) -> None:
        self.deadline = (
            time.monotonic() + self.timeout_sec if self.timeout_sec > 0 else None
        )

    def remaining(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    def _step(self, phase: str) -> bool:
        return self.manager._run_step(
            sandbox_session=self.sandbox,
            phase=phase,
            stream_output=self.stream_output,
            timeout_sec=self.remaining(),
            budget_sec=self.timeout_sec,
        )

    def _push(self, name: str, data: Mapping[str, object]) -> None:
        workspace = self.sandbox.workspace_dir
        write_workspace_text(workspace / name, json.dumps(data, ensure_ascii=False))
        self.manager.backend.push_files(self.sandbox.sandbox_name, workspace, [name])

    async def diagnose(self) -> tuple[str, bool]:
        if await asyncio.to_thread(self._step, DIAGNOSIS):
            report = self.manager._budget_report(
                self.sandbox, session_dir=self.session.session_dir
            )
            # The stopped worker cannot write the report for submission.
            self._push(REPORT_FILENAME, DiagnosisReport(report=report))
            return report, True

        workspace = self.sandbox.workspace_dir
        self.manager.backend.pull_files(
            self.sandbox.sandbox_name, workspace, [REPORT_FILENAME]
        )
        try:
            payload: DiagnosisReport = json.loads(
                read_workspace_text(workspace / REPORT_FILENAME)
            )
            report = payload["report"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Agent diagnosis step left no report: {exc}") from exc
        if not isinstance(report, str):
            raise RuntimeError("Agent diagnosis step left a non-text report")
        return report, False

    def resume(self, report: str) -> None:
        from nika.execution.schedule import continuation_prompt

        task = json.loads(
            read_workspace_text(self.sandbox.workspace_dir / TASK_FILENAME)
        )
        task["task_description"] = continuation_prompt(
            self.session.task_description, report
        )
        self._push(TASK_FILENAME, task)

    async def wait(
        self, scheduler: SessionScheduler | RemoteSessionScheduler, revision: int
    ) -> None:
        remaining = self.remaining()
        if remaining is not None and remaining <= 0:
            raise AgentTimeoutError("Agent observation exceeded agent.timeout_sec")
        scheduler.wait_for_progress(revision, 1.0)

    def prepare_submission(self) -> None:
        if self.sandbox.trace_mirror is not None:
            self.sandbox.trace_mirror.set_phase(SUBMISSION)
        if self.sandbox.call_log is not None:
            self.sandbox.call_log.set_phase(SUBMISSION)

    async def submit(self, report: str, context: dict) -> None:
        # The worker reads the report from the workspace, also after a budget stop.
        self._push(SUBMISSION_CONTEXT_FILENAME, context)
        if await asyncio.to_thread(self._step, SUBMISSION):
            # submit() records the answer when called. Missing answers are scored
            # as no submission.
            self.manager._log_budget_stop(
                self.sandbox, SUBMISSION, self.session.session_dir
            ).log_agent_done(stopped_at_budget=True)

    async def map_report(
        self, mapper: ReportMapperProtocol, report: str, context: dict
    ) -> None:
        await run_with_timeout(
            mapper.run(
                report,
                context,
                session_id=self.sandbox.agent_session_id,
                scenario_name=self.session.scenario_name,
                trace_dir=self.session.session_dir,
                stream_output=self.stream_output,
            ),
            self.remaining(),
            self.timeout_sec,
        )
