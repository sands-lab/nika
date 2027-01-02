"""Commands for running diagnosis agents."""

from pathlib import Path

import typer

from agent.runtime.contract import REASONING_EFFORT_LEVELS
from nika.agents.config import activate_run_config, custom_provider_env
from nika.agents.provider_env import agent_providers
from nika.agents.registry import BUILTIN_AGENTS, AgentSpec
from nika.cli import run_options
from nika.cli.utils import parse_set_options
from nika.run_config.loader import (
    export_run_config_env,
    load_run_config,
    merge_cli,
)
from nika.run_config.providers import SUPPORTED_PROVIDERS as SUPPORTED_LLM_PROVIDERS

SUPPORTED_AGENT_TYPES = tuple(
    sorted(spec.id for spec in BUILTIN_AGENTS if spec.id != "mock")
)

agent_app = typer.Typer(help="Troubleshooting agents.")


def _agent_row(agent_id: str, spec: AgentSpec | None, failure: str = "") -> str:
    if spec is None:
        return f"  {agent_id:<20} {'user':<12} unavailable: {failure}"
    notes = []
    if spec.template is not None:
        notes.append(f"sandbox: {spec.template}")
    providers = ",".join(sorted(spec.providers)) if spec.requires_provider else "-"
    line = f"  {spec.id:<20} {spec.source:<12} {providers}"
    return f"{line}  [{'; '.join(notes)}]" if notes else line


@agent_app.command("list")
def agent_list() -> None:
    """Print available agents (built-in and added), LLM providers, and effort levels."""
    from nika.agents.custom import list_custom_agents
    from nika.agents.plugins import list_external_agents

    typer.echo("agent_types:")
    for spec in BUILTIN_AGENTS:
        if spec.id in SUPPORTED_AGENT_TYPES:
            typer.echo(_agent_row(spec.id, spec))
    for agent_id, spec, failure in [*list_custom_agents(), *list_external_agents()]:
        typer.echo(_agent_row(agent_id, spec, failure))
    typer.echo("llm_providers:")
    for provider in SUPPORTED_LLM_PROVIDERS:
        typer.echo(f"  {provider}")
    effort_agents: dict[str, list[str]] = {}
    for spec in BUILTIN_AGENTS:
        if default := spec.default_reasoning_effort:
            effort_agents.setdefault(default, []).append(spec.id)
    for default, names in effort_agents.items():
        typer.echo(f"reasoning_effort ({', '.join(names)}; default {default}):")
        for level in REASONING_EFFORT_LEVELS:
            typer.echo(f"  {level}")


@agent_app.command("add")
def agent_add(
    path: Path = typer.Argument(
        ..., help="Agent project directory that contains nika-agent.yaml."
    ),
) -> None:
    """Register an agent developed outside NIKA so `-a <id>` can run it."""
    from nika.agents.plugins import MANIFEST_FILENAME, project_spec, update_registration

    project = path.expanduser().resolve()
    if project.is_file() and project.name == MANIFEST_FILENAME:
        project = project.parent
    try:
        spec = project_spec(project)
        update_registration(spec.id, project)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(f"Added agent {spec.id!r} ({spec.class_path}).")
    if spec.packages:
        typer.echo(
            "Its sandbox installs: "
            + ", ".join(spec.packages)
            + " (from PyPI, per run)."
        )
    typer.echo(f"Run it with: nika agent run -a {spec.id} --problem <task>")


@agent_app.command("remove")
def agent_remove(
    agent_id: str = typer.Argument(..., help="Agent id shown by `nika agent list`."),
) -> None:
    """Unregister an agent added with `nika agent add`; its project is untouched."""
    from nika.agents.plugins import update_registration

    try:
        update_registration(agent_id, None)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Removed agent {agent_id!r}.")


@agent_app.command("check")
def agent_check(
    llm_provider: str | None = typer.Option(
        None, "-p", "--provider", help="LLM provider (default: agent.provider)."
    ),
    model: str | None = typer.Option(
        None, "-m", "--model", help="Model id (default: agent.model)."
    ),
    base_url: str | None = typer.Option(
        None, "--base-url", help="Endpoint URL for provider=custom."
    ),
    run_config: run_options.RunConfigPath = None,
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Check that the configured LLM endpoint is up and serves the model."""
    from dataclasses import asdict

    from nika.agents.config import resolve_agent_model
    from nika.agents.endpoint_probe import probe_endpoint

    cfg = merge_cli(
        load_run_config(run_config),
        provider_lookup=agent_providers,
        llm_provider=llm_provider,
        model=model,
        base_url=base_url,
    )
    result = probe_endpoint(
        cfg.agent.provider,
        resolve_agent_model(cfg.agent.type, config=cfg, required=False),
        base_url=cfg.agent.base_url,
    )
    if as_json:
        import json

        typer.echo(json.dumps(asdict(result), indent=2))
    else:
        latency = f" ({result.latency_ms:.0f} ms)" if result.latency_ms else ""
        typer.echo(f"agent:    {cfg.agent.type}")
        typer.echo(f"provider: {result.provider}")
        typer.echo(f"model:    {result.model}")
        typer.echo(f"endpoint: {result.endpoint}")
        typer.secho(
            f"status:   {result.status}{latency}  {result.detail}",
            fg=typer.colors.GREEN if result.ok else typer.colors.RED,
        )
    if not result.ok:
        raise typer.Exit(code=1)


@agent_app.command("run")
def agent_run(
    agent_type: str | None = typer.Option(
        None,
        "-a",
        "--agent",
        help=(
            "Agent: built-in id, custom.<name> (src/agent/custom), id added with "
            "`nika agent add`, or "
            "module.path:ClassName (default: agent.type in run config)."
        ),
    ),
    llm_provider: run_options.Provider = None,
    model: run_options.Model = None,
    max_steps: run_options.MaxSteps = None,
    reasoning_effort: run_options.ReasoningEffort = None,
    access_role: run_options.AccessRole = None,
    base_url: run_options.BaseUrl = None,
    run_config: run_options.RunConfigPath = None,
    failure: str | None = typer.Option(
        None,
        "--problem",
        help=(
            "Task label: {scenario}_{failure} or "
            "{scenario}_{s|m|l}_{failure}. Deploys the lab, injects the fault, "
            "runs the agent, then closes the session."
        ),
    ),
    sets: list[str] | None = typer.Option(
        None,
        "--set",
        help="Task mode: override inject parameters as key=value.",
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        help="Task mode: results parent directory (default: nika.result_dir in run config).",
    ),
    session_id: str | None = typer.Option(
        None, "--session_id", help="Target session id (session mode only)."
    ),
    sandbox_backend: str | None = typer.Option(
        None,
        "--sandbox-backend",
        help="Select sbx or e2b. Uses the run config, then local AgentENV by default.",
    ),
    sandbox_keep_container: bool = typer.Option(
        False,
        "--sandbox-keep-container",
        help="Do not remove the sbx sandbox after the agent exits (debug).",
    ),
    sandbox_cpus: int | None = typer.Option(
        None,
        "--sandbox-cpus",
        help="CPU limit for the sandbox.",
    ),
    sandbox_memory: str | None = typer.Option(
        None,
        "--sandbox-memory",
        help="Memory limit for the sandbox (e.g. 8g).",
    ),
    sandbox_offline_sdk_wheels: bool | None = typer.Option(
        None,
        "--sandbox-offline-sdk-wheels/--no-sandbox-offline-sdk-wheels",
        help=(
            "Stage host-cached SDK wheels into the sandbox (faster SDK/SADE "
            "deploys; avoids re-downloading deps on every sbx start). "
            "Defaults to nika.sandbox.offline_sdk_wheels."
        ),
    ),
    sandbox_upstream_proxy: str | None = typer.Option(
        None,
        "--sandbox-proxy",
        help="Upstream proxy for sbx daemon.",
    ),
) -> None:
    """Run an end-to-end task, or run an agent on the current session."""
    run_options.validate_reasoning_effort(reasoning_effort)

    base_cfg = load_run_config(run_config)
    export_run_config_env(run_config)
    cfg = merge_cli(
        base_cfg,
        provider_lookup=agent_providers,
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        reasoning_effort=reasoning_effort,
        access_role=access_role,
        base_url=base_url,
        sandbox_backend=sandbox_backend,
        sandbox_keep=sandbox_keep_container or None,
        sandbox_cpus=sandbox_cpus,
        sandbox_memory=sandbox_memory,
        sandbox_offline_sdk_wheels=sandbox_offline_sdk_wheels,
        sandbox_upstream_proxy=sandbox_upstream_proxy,
    )

    activate_run_config(cfg)
    if failure is not None:
        if session_id is not None:
            raise typer.BadParameter(
                "Use either --problem (task mode) or --session_id (session mode), not both."
            )
        _run_one_shot(
            failure_label=failure,
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            sets=sets,
            result_dir=result_dir,
        )
        return

    if sets:
        raise typer.BadParameter("--set requires --problem.")
    if result_dir is not None:
        raise typer.BadParameter("--result_dir requires --problem (task mode).")

    from nika.workflows.agent.run import start_agent

    try:
        start_agent(
            agent_type,
            llm_provider,
            model,
            max_steps,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
            sandbox_keep_container=sandbox_keep_container,
            sandbox_cpus=sandbox_cpus,
            sandbox_memory=sandbox_memory,
            sandbox_offline_sdk_wheels=sandbox_offline_sdk_wheels,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _run_one_shot(
    *,
    failure_label: str,
    agent_type: str | None,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    sets: list[str] | None,
    result_dir: str | None,
) -> None:
    from nika.agents.config import resolve_agent_type, resolve_llm_provider
    from nika.agents.registry import get_agent_spec
    from nika.agents.sandbox.model_proxy import require_agent_credentials
    from nika.metrics.stack import ensure_monitoring_hooks_registered
    from nika.task import validate_inject_params
    from nika.workflows.benchmark.task_label import (
        parse_task_label,
        resolve_default_inject_params,
    )
    from nika.workflows.benchmark.trial_execution import run_single_case

    ensure_monitoring_hooks_registered()

    try:
        # Fail before deploying the environment.
        resolved_type = resolve_agent_type(agent_type)
        spec = get_agent_spec(resolved_type)
        provider = resolve_llm_provider(llm_provider, agent_type=resolved_type)
        if spec.template is not None and provider:
            with custom_provider_env():
                require_agent_credentials(resolved_type, provider)
        scenario, topo_size, failure_name = parse_task_label(failure_label)
        overrides = parse_set_options(sets)
        inject_params = resolve_default_inject_params(
            scenario,
            failure_name,
            topo_size,
            overrides=overrides or None,
        )
        validate_inject_params(failure_name, scenario, inject_params)
    except (FileNotFoundError, ValueError, ImportError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    try:
        run_single_case(
            row={
                "failure": failure_name,
                "scenario": scenario,
                "topo_size": topo_size,
                "inject": inject_params,
            },
            agent_type=resolved_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            result_dir=result_dir,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
