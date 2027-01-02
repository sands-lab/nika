"""Frontend run-settings checks, pinned-engine preflight, and job metadata."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from nika.engine_protocol import EngineDescription, TaskList
from nika.net_env.utils.kathara.docker_files.docker_images import image_repository
from nika.release import catalog
from nika.release.catalog import (
    RUN_CONFIG_FILENAME,
    BenchmarkRelease,
    ReleaseError,
    verify_engine,
    verify_task_list,
)
from nika.release.provenance import run_results_fields
from nika.run_config.schema import RunConfig
from nika.utils.session_artifacts import write_json_atomic


class BenchmarkOptions(TypedDict):
    agent_type: str
    llm_provider: str | None
    model: str
    max_steps: int
    result_dir: str
    session_tag: str | None
    batch_size: int
    heavy_batch_size: int
    case_timeout: int
    resume: bool
    continue_on_error: bool
    retry_passes: int


def resolve_benchmark_options(
    config: RunConfig, *, provider: str | None = None, model: str | None = None
) -> BenchmarkOptions:
    """Resolve one effective configuration before starting any worker or lab.

    A provider passed explicitly on the CLI must be checked even for an agent
    that normally ignores the configured provider.
    """
    from nika.agents.config import (
        custom_provider_env,
        resolve_agent_model,
        resolve_llm_provider,
    )
    from nika.agents.registry import get_agent_spec
    from nika.agents.sandbox.model_proxy import require_agent_credentials

    agent = config.agent.type
    provider = resolve_llm_provider(provider, agent_type=agent, config=config)
    model = resolve_agent_model(agent, model, config=config)
    if provider and get_agent_spec(agent).template is not None:
        with custom_provider_env(config):
            require_agent_credentials(agent, provider)
    batch = config.benchmark
    return BenchmarkOptions(
        agent_type=agent,
        llm_provider=provider,
        model=model,
        max_steps=config.agent.max_steps,
        result_dir=config.nika.result_dir,
        session_tag=batch.session_tag,
        batch_size=batch.batch_size,
        heavy_batch_size=batch.heavy_batch_size,
        case_timeout=batch.case_timeout_sec,
        resume=batch.resume,
        continue_on_error=batch.continue_on_error,
        retry_passes=batch.retry_passes,
    )


@dataclass(frozen=True)
class PinnedEngineCapabilities:
    """Known Contract B/C capabilities for immutable pinned release engines."""

    native_oracle: bool = True
    phase_tool_limits: bool = True


# What the engines of published releases support. They predate capability
# advertisement, so each published pin of a release (``PUBLISHED_COMMITS``)
# gets its release's entry.
RELEASE_ENGINE_CAPABILITIES: dict[str, PinnedEngineCapabilities] = {
    # The gateway rejects nonempty caps. The image also predates
    # nika.agents.oracle and benchmark_engine.use_engine/EngineClient.
    "0.1.0": PinnedEngineCapabilities(native_oracle=False, phase_tool_limits=False),
    # Ships native Oracle, but its GatewayRequest (extra="forbid") and
    # AgentSettings do not accept per-phase tool_call_limits.
    "0.2.0": PinnedEngineCapabilities(native_oracle=True, phase_tool_limits=False),
}
# An engine that answers ``describe`` without capabilities and is not a
# published pin gets none of the optional features.
_UNKNOWN_ENGINE = PinnedEngineCapabilities(native_oracle=False, phase_tool_limits=False)


def published_engine_capabilities() -> dict[str, PinnedEngineCapabilities]:
    """Capabilities of every published pin, keyed by its 12-character prefix."""
    from nika.release.official import PUBLISHED_COMMITS

    return {
        commit[:12]: caps
        for version, caps in RELEASE_ENGINE_CAPABILITIES.items()
        for commit in PUBLISHED_COMMITS[version]
    }


def _normalize_pin_key(pin_ref: Any) -> str | None:
    """Resolve an engine tag, commit SHA, or image ref to a published pin key."""
    if not isinstance(pin_ref, str):
        return None
    raw = pin_ref.strip()
    if not raw or raw.startswith("sha256:"):
        return None
    without_digest = raw.split("@", 1)[0]
    candidate = (
        without_digest.rsplit(":", 1)[1].strip()
        if ":" in without_digest
        else without_digest
    )
    from nika.release.official import PUBLISHED_COMMITS

    published = {commit for commits in PUBLISHED_COMMITS.values() for commit in commits}
    if candidate in published or candidate in {c[:12] for c in published}:
        return candidate[:12]
    return None


def pinned_engine_tag(
    engine: Mapping[str, Any] | str | None,
    *,
    release_version: str | None = None,
) -> str | None:
    """Extract a known pinned-engine key from a manifest engine block or image ref."""
    explicit_tag = False
    if isinstance(engine, Mapping):
        if engine.get("tag") or engine.get("commit"):
            explicit_tag = True
        else:
            raw_image = engine.get("image")
            if isinstance(raw_image, str):
                image_ref = raw_image.strip()
                if image_ref and not image_ref.startswith("sha256:"):
                    explicit_tag = True
        for field in ("tag", "commit", "image"):
            key = _normalize_pin_key(engine.get(field))
            if key is not None:
                return key
    elif isinstance(engine, str):
        key = _normalize_pin_key(engine)
        if key is not None:
            return key
        if engine.strip() and not engine.strip().startswith("sha256:"):
            explicit_tag = True
    if not explicit_tag and release_version:
        from nika.release.official import PUBLISHED_COMMITS

        commits = PUBLISHED_COMMITS.get(str(release_version).strip())
        if commits:
            return _normalize_pin_key(commits[0])
    return None


def pinned_engine_capabilities(
    pin_ref: Mapping[str, Any] | str | None,
    *,
    release_version: str | None = None,
    description: EngineDescription | None = None,
) -> tuple[str | None, PinnedEngineCapabilities]:
    """Return ``(pin_key, capabilities)`` for a pinned engine.

    A published pin gets its release's capabilities, and an engine that answered
    ``describe`` without advertising any gets none. Without a description, an
    unknown reference is the current engine, which supports everything.
    """
    if description is not None:
        advertised = description.capabilities
        if advertised is not None:
            return (
                description.engine_commit or description.release_version,
                PinnedEngineCapabilities(
                    native_oracle=advertised.get("native_oracle") is True,
                    phase_tool_limits=advertised.get("tool_call_limits") is True,
                ),
            )
        pin_ref = description.engine_commit or pin_ref
        release_version = description.release_version
    key = pinned_engine_tag(pin_ref, release_version=release_version)
    if key is not None:
        return key, published_engine_capabilities()[key]
    if description is not None:
        return description.engine_commit or description.release_version, _UNKNOWN_ENGINE
    return None, PinnedEngineCapabilities()


def check_pinned_engine_capabilities(
    pin_ref: Mapping[str, Any] | str | None,
    *,
    agent_type: str | None,
    tool_call_limits: Mapping[Any, int] | None = None,
    release_ref: str | None = None,
    release_version: str | None = None,
    description: EngineDescription | None = None,
) -> None:
    """Fail early when requested agent or tool-limit options are unsupported by a pin."""
    pin, caps = pinned_engine_capabilities(
        pin_ref, release_version=release_version, description=description
    )
    if pin is None:
        return
    engine_label = (
        f"release {release_ref} (pinned engine {pin})"
        if release_ref
        else f"pinned engine {pin}"
    )
    advertised = description is not None and description.capabilities is not None
    if agent_type == "oracle" and not caps.native_oracle:
        reason = (
            "the engine does not advertise native_oracle"
            if advertised
            else f"pinned engine {pin} does not ship nika.agents.oracle"
        )
        raise ReleaseError(
            f"Agent 'oracle' is not supported on {engine_label}: {reason}. "
            "Use another agent or a release whose engine includes the native solver."
        )
    if tool_call_limits and not caps.phase_tool_limits:
        if advertised:
            reason = "the engine does not advertise tool_call_limits"
        elif pin == "489acb5e74e4":
            reason = "the gateway rejects nonempty tool_call_limits"
        else:
            reason = "GatewayRequest forbids the tool_call_limits field"
        phases = ", ".join(sorted(str(phase) for phase in tool_call_limits))
        raise ReleaseError(
            f"Per-phase tool-call limits ({phases}) are not supported on {engine_label}: "
            f"{reason}. "
            "Unset agent.tool_call_limits or use a release engine that supports them."
        )


def check_run_settings(
    release: BenchmarkRelease,
    *,
    agent_type: str | None,
    description: EngineDescription | None = None,
) -> None:
    """Refuse run settings that conflict with *release*'s ``evaluation``.

    The access policy is part of the task, a trial may not outlast
    ``max_trial_sec``, and only the listed submission modes are allowed.
    """
    from nika.agents.config import (
        resolve_agent_timeout,
        resolve_agent_type,
        resolve_submission_settings,
    )
    from nika.agents.registry import find_agent_spec
    from nika.mcp.gateway.access import configured_access
    from nika.run_config.loader import get_run_config

    configured = configured_access()
    if configured.policy != release.access.policy:
        raise ReleaseError(
            f"Release {release.ref} fixes the agent's access policy "
            f"({release.access.policy.model_dump()}); agent.access.role "
            f"{configured.role!r} selects a different one. Release runs use the "
            "release's policy."
        )
    timeout = resolve_agent_timeout()
    limit = release.max_trial_sec
    if limit is not None:
        if timeout <= 0:
            raise ReleaseError(
                f"agent.timeout_sec ({timeout}s) disables the agent timeout, "
                f"which violates release {release.ref}'s {limit}s bound "
                "(evaluation.max_trial_sec); set 0 < agent.timeout_sec <= "
                f"{limit}."
            )
        if timeout > limit:
            raise ReleaseError(
                f"agent.timeout_sec ({timeout}s) exceeds the {limit}s for which "
                f"release {release.ref}'s tasks stay valid (evaluation.max_trial_sec)."
            )
    resolved_agent = resolve_agent_type(agent_type)
    engine_spec = release.manifest.get("engine")
    if isinstance(engine_spec, Mapping) and (
        description is not None or not engine_spec.get("image")
    ):
        check_pinned_engine_capabilities(
            engine_spec,
            agent_type=resolved_agent,
            tool_call_limits=get_run_config().agent.tool_call_limits,
            release_ref=release.ref,
            release_version=release.version,
            description=description,
        )
    # Host-run agents (mock, oracle) answer from the ground truth themselves.
    spec = find_agent_spec(resolved_agent)
    if spec is not None and spec.template is None and release.manifest.get("engine"):
        from nika.firecracker import firecracker_enabled
        from nika.remote.config import is_remote_enabled

        if firecracker_enabled():
            raise ReleaseError(
                f"Agent {spec.id!r} needs a local session and ground truth. The pinned "
                "engine runs inside a Firecracker VM. Use a sandbox agent or run natively."
            )
        if is_remote_enabled():
            raise ReleaseError(
                f"Agent {spec.id!r} runs in the NIKA process and reads the "
                "trial's session and ground truth on this host. With NIKA Remote, "
                f"release {release.ref}'s benchmark engine keeps them on the lab "
                "host, so use an agent that runs in a sandbox, or run the release "
                "without NIKA Remote."
            )
    if spec is not None and spec.template is not None:
        mode = resolve_submission_settings().mode
        if mode not in release.submission_modes:
            raise ReleaseError(
                f"Release {release.ref} allows submission modes "
                f"{list(release.submission_modes)}, not {mode!r}."
            )


def pinned_release_tasks(release: BenchmarkRelease) -> TaskList:
    """Get canonical tasks and check the identity of both copies of the split."""
    from nika.config import cache_dir
    from nika.workflows.benchmark.engine_lifecycle import release_engine_client

    for name, meta in release.splits.items():
        catalog._check_split_hash(
            release.manifest["splits"][name] or {},
            release.root / meta["cases_file"],
            name=name,
        )
    try:
        cache_dir().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="nika-list-tasks-", dir=cache_dir()
        ) as tmp:
            with release_engine_client(
                release.manifest["engine"], results_root=Path(tmp), name=release.version
            ) as (engine, _):
                engine.select_release_api(release)
                verify_engine(release, engine.describe(release.version))
                listed = engine.list_tasks(release.version, release.split)
                verify_task_list(release, listed)
                return listed
    except (RuntimeError, OSError) as exc:
        raise ReleaseError(
            f"Cannot list tasks on the pinned engine of {release.ref}: {exc}"
        ) from exc


def preflight_release(
    release: BenchmarkRelease,
    *,
    check_images: bool = True,
) -> int:
    """Validate release integrity before deployment and return the verified task count.

    For in-process releases, ``check_images`` prepares missing lab images.
    Pinned engines prepare their own images when they deploy a lab.

    Raises ``ReleaseError`` on the first failure.
    """
    if release.manifest.get("engine") is not None:
        return len(pinned_release_tasks(release).tasks)
    release_scenarios = catalog.verify_local_release_tasks(release)
    required = list(release.images.get("required") or [])
    if check_images and required:
        # Frozen manifests may name images without the pin NIKA now deploys
        # (e.g. ``nika/base``, ``kathara/p4``); ensure the pinned references.
        current = {
            image_repository(ref): ref
            for ref in catalog.collect_images_for_scenarios(release_scenarios)
        }
        catalog.ensure_release_images(
            release, [current.get(image_repository(ref)) or ref for ref in required]
        )
    return release.case_count


def build_run_identity(
    *,
    agent_type: str | None,
    model: str | None,
    case_timeout_sec: int,
    official: bool,
    llm_provider: str | None = None,
    max_steps: int | None = None,
    n_trials: int = 1,
    engine: EngineDescription | None = None,
    pinned_engine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Agent/run fields shared by release and ad-hoc ``--config`` run configs.

    *engine* is the benchmark engine's ``describe`` result for a release run,
    and *pinned_engine* the ``tag`` and ``image`` of its container, if any;
    both go into the run's provenance.
    """
    from nika.agents.config import (
        resolve_agent_timeout,
        resolve_max_tokens,
        resolve_reasoning_effort,
        resolve_sampling,
    )
    from nika.mcp.gateway.access import configured_access
    from nika.run_config.loader import get_run_config

    agent = get_run_config().agent
    limits = dict(agent.tool_call_limits)
    policy = {
        "access": configured_access().policy.model_dump(mode="json"),
        "tool_call_limits": limits,
    }
    commit, dirty = catalog.read_git_commit()
    run_id = os.urandom(8).hex()
    return {
        "run_id": run_id,
        "nika_git_commit": commit,
        "nika_git_dirty": dirty,
        "case_timeout_sec": case_timeout_sec,
        "agent_type": agent_type,
        "llm_provider": llm_provider,
        "model": model,
        "max_steps": max_steps,
        "max_tokens": resolve_max_tokens(agent_type) if agent_type else None,
        "sampling": resolve_sampling(agent_type) if agent_type else None,
        "agent_timeout_sec": resolve_agent_timeout(),
        "reasoning_effort": resolve_reasoning_effort(agent_type),
        "tool_call_limits": limits,
        "policy_sha256": hashlib.sha256(
            json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "access_role": agent.access.role,
        "fixed_model": agent.fixed_model,
        "enable_skills": agent.enable_skills,
        "submit_reject_limit": agent.submit_reject_limit,
        "submission": agent.submission.identity(),
        "n_trials": int(n_trials),
        "official": official,
        **run_results_fields(
            engine,
            pinned=pinned_engine,
            commit=commit,
            dirty=dirty,
            host_facts=_observed_host_facts() if engine is None else None,
        ),
    }


def _observed_host_facts():
    from nika.remote.host_info import engine_host_info

    return engine_host_info()


def build_job_metadata(
    release: BenchmarkRelease,
    *,
    agent_type: str | None,
    model: str | None,
    case_timeout_sec: int,
    official: bool,
    llm_provider: str | None = None,
    max_steps: int | None = None,
    n_trials: int = 1,
    engine: EngineDescription | None = None,
    pinned_engine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # The manifest-only check precedes engine startup. Enforce the actual
    # engine's advertised limits before writing a job or launching any trial.
    if engine is not None and (
        engine.capabilities is not None or pinned_engine is not None
    ):
        from nika.run_config.loader import get_run_config

        check_pinned_engine_capabilities(
            release.manifest.get("engine"),
            description=engine,
            agent_type=agent_type,
            tool_call_limits=get_run_config().agent.tool_call_limits,
            release_ref=release.ref,
        )
    return {
        "benchmark_id": release.id,
        "version": release.version,
        "benchmark_ref": release.ref,
        "split": release.split,
        "split_sha256": (
            engine.task_file_sha256.get(release.cases_path.name) if engine else None
        )
        or (release.manifest["splits"][release.split] or {}).get("sha256")
        or hashlib.sha256(release.cases_path.read_bytes()).hexdigest(),
        "case_count": release.case_count,
        "scoring": release.scoring,
        "tools": {
            "allowed_mcp_servers": release.tools.get("allowed_mcp_servers"),
        },
        "resources": release.resources,
        "defaults": release.defaults,
        **build_run_identity(
            agent_type=agent_type,
            model=model,
            case_timeout_sec=case_timeout_sec,
            official=official,
            llm_provider=llm_provider,
            max_steps=max_steps,
            n_trials=n_trials,
            engine=engine,
            pinned_engine=pinned_engine,
        ),
    }


def write_job_metadata(result_dir: Path, job: dict[str, Any]) -> Path:
    """Write the run record and release lock file."""
    result_dir.mkdir(parents=True, exist_ok=True)
    run_path = result_dir / RUN_CONFIG_FILENAME
    write_json_atomic(run_path, job, sort_keys=True)
    fields = (
        "benchmark_id",
        "version",
        "split",
        "nika_git_commit",
        "nika_git_dirty",
        "agent_type",
        "model",
        "n_trials",
        "official",
        "run_id",
    )
    write_json_atomic(
        result_dir / "RELEASE.lock.json",
        {key: job.get(key) for key in fields},
        sort_keys=True,
    )
    return run_path


def release_fields_for_session(job: dict[str, Any]) -> dict[str, Any]:
    """Subset of job metadata stamped onto each session ``run.json``."""
    run_id = job.get("run_id")
    return {
        "benchmark_id": job.get("benchmark_id"),
        "benchmark_version": job.get("version"),
        "benchmark_split": job.get("split"),
        "benchmark_run_id": run_id,
        "benchmark_official": job.get("official"),
        "benchmark_n_trials": job.get("n_trials"),
        "scoring_id": (job.get("scoring") or {}).get("id"),
        "nika_git_commit": job.get("nika_git_commit"),
        "nika_git_dirty": job.get("nika_git_dirty"),
    }
