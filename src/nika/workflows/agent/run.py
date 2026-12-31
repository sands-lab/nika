"""Run a troubleshooting agent against the current session task."""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import urlparse

from nika.agents.config import (
    custom_provider_env,
    resolve_agent_model,
    resolve_agent_timeout,
    resolve_agent_type,
    resolve_llm_provider,
    resolve_max_steps,
    resolve_max_tokens,
    resolve_reasoning_effort,
    resolve_sampling,
    resolve_submission_settings,
)
from nika.agents.mcp_config import engine_gateway
from nika.agents.registry import create_agent, get_agent_spec, run_agent
from nika.agents.sandbox.backend import backend_class, get_backend
from nika.agents.sandbox.config import SandboxConfig, resolve_sandbox_config
from nika.engine_protocol import AgentAccess, GatewayRequest, TrialHandle
from nika.utils.logger import bind_session_dir, elapsed_ms, log_error_event, log_event
from nika.utils.session import AgentRecord, Session

if TYPE_CHECKING:
    from nika.evaluation.report_mapper import ReportMapper
    from nika.run_config.schema import AgentSubmissionSettings


class _WorkerOptions(TypedDict):
    model: str
    max_steps: int
    reasoning_effort: str | None
    max_tokens: int | None
    llm_provider: str | None
    stream_output: bool


@custom_provider_env()
def start_agent(
    agent_type: str | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    *,
    session_id: str | None = None,
    task_description: str | None = None,
    reasoning_effort: str | None = None,
    stream_output: bool = True,
    check_fault_presence: bool = False,
    sandbox_keep_container: bool | None = None,
    sandbox_cpus: int | None = None,
    sandbox_memory: str | None = None,
    sandbox_offline_sdk_wheels: bool | None = None,
    access: AgentAccess | None = None,
    diagnosis_ready: Callable[[], None] | None = None,
    trial_record: AgentRecord | None = None,
    trial_handle: TrialHandle | None = None,
) -> None:
    """Run the engine's task or, for an existing session, the session's own prompt."""
    from nika.benchmark_engine import benchmark_engine
    from nika.benchmark_engine.client import EngineClient
    from nika.evaluation.report_mapper import ReportMapper
    from nika.run_config.loader import get_run_config
    from nika.run_config.schema import AgentSubmissionSettings

    logging.basicConfig(level=logging.INFO)
    session = trial_record or Session().load_running_session(session_id=session_id)
    agent_id = session.resolve_agent_session_id()

    if not stream_output:
        from nika.workflows.benchmark.display import quiet_third_party_logging

        quiet_third_party_logging()

    agent_type = resolve_agent_type(agent_type)
    max_steps = resolve_max_steps(max_steps)
    timeout_sec = resolve_agent_timeout()
    reasoning_effort = resolve_reasoning_effort(agent_type, reasoning_effort)
    max_tokens = resolve_max_tokens(agent_type)
    llm_provider = resolve_llm_provider(llm_provider, agent_type=agent_type)
    model = resolve_agent_model(agent_type, model)
    if task_description is None:
        task_description = getattr(session, "task_description", None)
        if not isinstance(task_description, str):
            raise ValueError("The session does not contain a task description")

    # Reference plans contain executable evidence checks owned by the injector.
    # The engine image runs the entire native pipeline, including its gateway.
    if agent_type == "oracle":
        engine = benchmark_engine()
        if isinstance(engine, EngineClient) and engine.container is not None:
            from nika.workflows.benchmark.engine_lifecycle import run_oracle
            from nika.workflows.benchmark.run_settings import (
                check_pinned_engine_capabilities,
            )

            tool_call_limits = {
                key: value
                for key, value in get_run_config().agent.tool_call_limits.items()
            }
            benchmark_version = getattr(session, "benchmark_version", None)
            check_pinned_engine_capabilities(
                engine.container.image,
                agent_type="oracle",
                tool_call_limits=tool_call_limits,
                release_ref=benchmark_version,
                release_version=benchmark_version,
                description=engine.release_description,
            )
            return run_oracle(
                engine.container,
                api_version=engine.api_version,
                attempt=engine._attempt_for(trial_handle) if trial_handle else None,
                handle=trial_handle
                or TrialHandle(
                    session_id=session.session_id,
                    agent_session_id=session.resolve_agent_session_id(),
                    trial_dir=session.session_dir,
                ),
                diagnosis_ready=diagnosis_ready,
                task_description=task_description,
                access=access,
                check_fault_presence=check_fault_presence,
                model=model,
                max_steps=max_steps,
                reasoning_effort=reasoning_effort,
                stream_output=stream_output,
                timeout_sec=timeout_sec,
                tool_call_limits=tool_call_limits,
            )

    sandboxed = get_agent_spec(agent_type).template is not None
    if sandboxed and llm_provider == "custom":
        from nika.agents.sandbox.model_proxy import require_agent_credentials

        require_agent_credentials(agent_type, llm_provider)
    # Native reference agents produce their own structured answers.
    submission = (
        resolve_submission_settings() if sandboxed else AgentSubmissionSettings()
    )
    # Capture mapper credentials before the worker selects its provider.
    mapper = ReportMapper.from_settings(
        submission, max_tokens=get_run_config().agent.max_tokens
    )
    launch = _AgentLaunch(
        trial_handle=trial_handle,
        session=session,
        agent_type=agent_type,
        model=model,
        llm_provider=llm_provider,
        max_steps=max_steps,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        timeout_sec=timeout_sec,
        stream_output=stream_output,
        sandboxed=sandboxed,
        sandbox=resolve_sandbox_config(
            keep_container=sandbox_keep_container,
            cpus=sandbox_cpus,
            memory=sandbox_memory,
            offline_sdk_wheels=sandbox_offline_sdk_wheels,
        ),
    )
    launch.prepare(submission, scheduled=diagnosis_ready is not None)
    with launch.lifecycle(diagnosis_ready, check_fault_presence) as release:
        launch.execute(agent_id, task_description, access, mapper, release)


@dataclass(frozen=True)
class _AgentLaunch:
    """Resolved host-side settings shared by native and sandbox workers."""

    session: AgentRecord
    agent_type: str
    model: str
    llm_provider: str | None
    max_steps: int
    max_tokens: int | None
    reasoning_effort: str | None
    timeout_sec: int
    stream_output: bool
    sandboxed: bool
    sandbox: SandboxConfig
    trial_handle: TrialHandle | None = None

    def prepare(
        self, submission: "AgentSubmissionSettings", *, scheduled: bool
    ) -> None:
        """Prepare the worker image before marking the session as started."""
        if self.sandboxed:
            backend = get_backend(self.sandbox)
            images = backend.prepare_templates([self.agent_type])
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
            )

            ensure_nika_docker_images(images)

        fields = {
            "llm_provider": self.llm_provider,
            "reasoning_effort": self.reasoning_effort,
            "max_tokens": self.max_tokens,
            "sampling": resolve_sampling(self.agent_type),
        }
        metadata = {k: v for k, v in fields.items() if v is not None}
        self.session.start_session(
            agent_type=self.agent_type,
            model=self.model,
            submission=submission.identity(),
            **metadata,
        )
        bind_session_dir(self.session.session_dir)
        # Some agent imports re-enable third-party logging.
        if not self.stream_output:
            from nika.workflows.benchmark.display import quiet_third_party_logging

            quiet_third_party_logging()
        log_event(
            "agent_preparing" if scheduled else "agent_start",
            f"Starting agent: {self.agent_type} (model={self.model}) in session {self.session.session_id}"
            + (" [sandbox]" if self.sandboxed else ""),
            session_id=self.session.session_id,
            agent_type=self.agent_type,
            model=self.model,
            sandbox=self.sandboxed,
            max_steps=self.max_steps,
            timeout_sec=self.timeout_sec,
            submission_mode=submission.mode,
        )

    @contextmanager
    def lifecycle(
        self, ready: Callable[[], None] | None, check_fault_presence: bool
    ) -> Iterator[Callable[[], None] | None]:
        """Start scheduled timing and presence checks only after the scheduler releases diagnosis."""
        from nika.execution.presence import PresenceWatch

        session_id, directory = self.session.session_id, self.session.session_dir
        watch = None
        if check_fault_presence:
            from functools import partial

            from nika.benchmark_engine import benchmark_engine
            from nika.benchmark_engine.client import EngineClient

            engine = benchmark_engine()
            if self.trial_handle and isinstance(engine, EngineClient):
                watch = PresenceWatch(
                    session_id,
                    directory,
                    check=partial(engine.fault_check, self.trial_handle),
                )
            else:
                watch = PresenceWatch(session_id, directory)
        started = time.perf_counter()

        def release() -> None:
            nonlocal started
            assert ready is not None
            ready()
            if watch is not None:
                watch.start()
            started = time.perf_counter()
            log_event(
                "agent_start",
                f"Starting scheduled diagnosis: {self.agent_type}",
                session_id=session_id,
                agent_type=self.agent_type,
                model=self.model,
            )

        try:
            if watch is not None and ready is None:
                watch.start()
                started = time.perf_counter()
            if self.stream_output:
                effort = (
                    f" | Reasoning effort: {self.reasoning_effort}"
                    if self.reasoning_effort
                    else ""
                )
                mode = " | Sandbox: enabled" if self.sandboxed else ""
                print(
                    f"Session {session_id}\n"
                    f"Agent: {self.agent_type} | Model: {self.model}{effort}{mode}\n"
                    f"Results: {directory}\n",
                    flush=True,
                )
            yield release if ready is not None else None
        except BaseException as exc:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            if not interrupted:
                try:
                    log_error_event(
                        "agent_error",
                        f"Agent run failed for session {session_id}: {exc}",
                        session_id=session_id,
                        agent_type=self.agent_type,
                        model=self.model,
                        error=str(exc),
                        error_type=type(exc).__name__,
                        duration_ms=elapsed_ms(started),
                    )
                except Exception as diagnostic:  # noqa: BLE001 - diagnostic must not mask failure
                    exc.add_note(f"Could not record agent failure: {diagnostic}")
            if watch is not None:
                try:
                    # Keep interrupt cleanup within the worker's grace period.
                    if interrupted:
                        watch.cancel()
                    else:
                        watch.finish()
                except Exception as cleanup:  # noqa: BLE001 - cleanup must not mask failure
                    exc.add_note(f"Could not stop fault checks: {cleanup}")
            raise

        if watch is not None:
            watch.finish()
        self.session.end_session()
        log_event(
            "agent_end",
            f"Agent run completed for session {session_id}",
            session_id=session_id,
            agent_type=self.agent_type,
            duration_ms=elapsed_ms(started),
        )
        if self.stream_output:
            print(f"\nDone. Results saved to {directory}\n", flush=True)

    def execute(
        self,
        agent_id: str,
        prompt: str,
        access: AgentAccess | None,
        mapper: "ReportMapper | None",
        release: Callable[[], None] | None,
    ) -> None:
        """Keep the gateway open for both phases and close it before pulling artifacts."""
        from nika.benchmark_engine import benchmark_engine
        from nika.benchmark_engine.client import EngineClient
        from nika.benchmark_engine.lab_host import LabHostEngineClient
        from nika.remote.config import is_remote_enabled
        from nika.run_config.loader import get_run_config

        engine = benchmark_engine()
        lab_engine = engine if isinstance(engine, LabHostEngineClient) else None
        tool_call_limits = get_run_config().agent.tool_call_limits or None
        if isinstance(engine, EngineClient) and engine.container is not None:
            from nika.workflows.benchmark.run_settings import (
                check_pinned_engine_capabilities,
            )

            benchmark_version = getattr(self.session, "benchmark_version", None)
            check_pinned_engine_capabilities(
                engine.container.image,
                agent_type=self.agent_type,
                tool_call_limits=tool_call_limits,
                release_ref=benchmark_version,
                release_version=benchmark_version,
                description=engine.release_description,
            )

        backend = backend_class(self.sandbox.backend)
        request = GatewayRequest(
            access=access,
            tool_call_limits=tool_call_limits,
            sandbox=self.sandboxed,
            bind_host=backend.gateway_bind_host if self.sandboxed else None,
            agent_host=backend.gateway_agent_host,
        )
        worker = _WorkerOptions(
            model=self.model,
            max_steps=self.max_steps,
            reasoning_effort=self.reasoning_effort,
            max_tokens=self.max_tokens,
            llm_provider=self.llm_provider,
            stream_output=self.stream_output,
        )
        session_id, directory = self.session.session_id, self.session.session_dir
        with ExitStack() as stack:
            endpoints = stack.enter_context(
                engine_gateway(
                    session_id, directory, request, agent_id, self.trial_handle
                )
            )
            if lab_engine is not None:
                stack.enter_context(
                    lab_engine.follow_logs(
                        TrialHandle(
                            session_id=session_id,
                            agent_session_id=agent_id,
                            trial_dir=str(directory),
                        )
                    )
                )
            elif is_remote_enabled():
                from nika.remote.workflows import follow_remote_logs

                stack.enter_context(follow_remote_logs(session_id, directory))
            if self.sandboxed:
                from nika.agents.sandbox.manager import SandboxManager

                SandboxManager(self.sandbox).run(
                    session=self.session,
                    task_description=prompt,
                    agent_type=self.agent_type,
                    timeout_sec=self.timeout_sec,
                    mcp_gateway_agent_url=endpoints.agent_url,
                    # The frontend may reach a remote gateway via a forwarded port.
                    gateway_port=int(urlparse(endpoints.agent_url).port or 0),
                    report_mapper=mapper,
                    before_diagnosis=release,
                    **worker,
                )
            else:
                agent = create_agent(self.agent_type, session_id=agent_id, **worker)
                if release is not None:
                    release()
                run_agent(
                    agent,
                    prompt,
                    host_session_id=session_id,
                    timeout_sec=self.timeout_sec,
                    report_mapper=mapper,
                )
        # A lab-host engine returned the trial's files when the gateway closed.
        if lab_engine is None and is_remote_enabled():
            from nika.remote.workflows import pull_session_artifacts

            pull_session_artifacts(session_id, directory)
