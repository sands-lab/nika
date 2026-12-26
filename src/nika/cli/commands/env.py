"""Commands for deploying and listing network environments."""

import typer

from nika.cli.utils import env_id_from_lab, fmt_table, human_age
from nika.config import ENV_RESULT_DIR
from nika.telemetry import TELEMETRY_KINDS

env_app = typer.Typer(help="Network lab scenarios (Kathara and Containerlab).")
_TELEMETRY_HELP = (
    f"Telemetry to attach, repeatable (supported: {', '.join(TELEMETRY_KINDS)}). "
    "Devices without support stay unconfigured."
)


@env_app.command("list")
def env_list() -> None:
    """Print scenario ids registered in the net env pool."""
    from nika.net_env.net_env_pool import list_all_net_envs

    headers = ["SCENARIO", "BACKENDS"]
    rows = [
        [name, ", ".join(spec.supported_backends)]
        for name, spec in sorted(list_all_net_envs().items())
    ]
    typer.echo(fmt_table(headers, rows))


@env_app.command("render")
def env_render(
    scenario: list[str] = typer.Option(
        ...,
        "--scenario",
        help="Scenario whose router configurations netlab generates; repeatable.",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Only check that the stored configurations match the current design.",
    ),
) -> None:
    """Generate and store the netlab router configurations a scenario deploys."""
    from importlib import import_module

    from nika.net_env.net_env_pool import get_net_env_instance, list_all_net_envs
    from nika.net_env.synthesis.rendered import (
        StaleRenderedConfigs,
        render,
        renderable,
        rendered_variants,
        stored_configs,
        stores_configs,
        variant,
    )

    stale = []
    for name in scenario:
        if not stores_configs(name):
            raise typer.BadParameter(
                f"{name} does not deploy stored configurations", param_hint="--scenario"
            )
        spec = list_all_net_envs()[name]
        env_cls = getattr(import_module(spec.module), spec.class_name)
        for options in rendered_variants(env_cls, name):
            env = get_net_env_instance(name, rendered=False, **options)
            if not renderable(env):
                typer.echo(
                    f"{name} {options}: netlab cannot generate it; NIKA renders it"
                )
                continue
            if check:
                try:
                    stored_configs(env)
                except StaleRenderedConfigs as exc:
                    stale.append(str(exc))
                    continue
                typer.echo(f"{name} {variant(env)}: current")
            else:
                typer.echo(f"{name} {variant(env)}: {render(env)}")
    if stale:
        typer.echo("\n".join(stale), err=True)
        raise typer.Exit(1)


@env_app.command("run")
def env_run(
    name: str = typer.Argument(
        ..., metavar="NAME", help="Scenario id (see `nika env list`)."
    ),
    size: str | None = typer.Option(
        None,
        "-s",
        "--size",
        help="Topology size s, m, or l (required only for scalable scenarios).",
    ),
    igp: str | None = typer.Option(
        None,
        "--igp",
        help=(
            "Interior gateway protocol: isis or ospf "
            "(ISP topology scenarios only; default: isis)."
        ),
    ),
    metric_strategy: str | None = typer.Option(
        None,
        "--metric-strategy",
        help=(
            "Link metric strategy: constant, routing_cost, or inv_capacity "
            "(ISP topology scenarios only; default: constant)."
        ),
    ),
    constant_metric: int | None = typer.Option(
        None,
        "--constant-metric",
        help=(
            "Metric value for constant strategy / fallbacks "
            "(ISP topology scenarios only; default: 10)."
        ),
    ),
    bgp_mode: str | None = typer.Option(
        None,
        "--bgp-mode",
        help=(
            "BGP preset: none, ibgp_rr, or ebgp "
            "(ISP topology scenarios only; default: none)."
        ),
    ),
    rpki: bool = typer.Option(
        False,
        "--rpki/--no-rpki",
        help=(
            "For RPKI, select a named RPKI ISP scenario from `nika env list` "
            "instead of passing --rpki."
        ),
    ),
    backend: str | None = typer.Option(
        None,
        "--backend",
        help=(
            "Lab backend: kathara or containerlab "
            "(multi-backend scenarios such as dc_clos and ISP default to kathara)."
        ),
    ),
    device_profile: str | None = typer.Option(
        None,
        "--device-profile",
        help=(
            "Router platform. ISP and dc_clos: frr, iosxr or routeros (kathara), "
            "nokia_srlinux or sonic (containerlab); defaults from --backend. "
            "campus_lan and enterprise_branch: frr (default), iosxr or "
            "routeros (size s for routeros, and size s for iosxr on dc_clos). "
            "min3clos: nokia_srlinux (default) or sonic."
        ),
    ),
    no_redeploy: bool = typer.Option(
        False,
        "--no-redeploy",
        help="If set, do not redeploy when the lab already exists.",
    ),
    static_validation: bool | None = typer.Option(
        None,
        "--static-validation/--no-static-validation",
        help=(
            "Run the optional Batfish verifier before deployment (Kathara FRR ISP "
            "and Containerlab SONiC ISP/min3clos). Defaults to "
            "nika.static_validation.enabled."
        ),
    ),
    telemetry: list[str] | None = typer.Option(
        None,
        "--telemetry",
        help=_TELEMETRY_HELP,
    ),
    traffic: str | None = typer.Option(
        None,
        "--traffic",
        help=(
            "Background traffic on top of the business workload: PATTERN[,KEY=VALUE...], "
            "e.g. gravity,load_mbps=4,flow_sizes=hadoop. Patterns: uniform, gravity, "
            "demand, permutation, hotspot, incast."
        ),
    ),
    instance_tag: str | None = typer.Option(
        None,
        "--instance-tag",
        help="Optional tag for lab instance naming; required for human-friendly concurrent runs.",
    ),
    result_dir: str | None = typer.Option(
        None,
        "--result_dir",
        envvar=ENV_RESULT_DIR,
        help="Results parent directory (default: results/). Session output goes to {result_dir}/{session_id}.",
    ),
) -> None:
    """Deploy one scenario and start a new session."""
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.execution.env_start import StartEnvOptions, start_net_env
    from nika.metrics.stack import ensure_monitoring_hooks_registered
    from nika.net_env.deploy_options import DeployOptions
    from nika.traffic.profiles import parse_traffic_option

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()

    start_options = StartEnvOptions(
        scenario=name,
        topo_size=size,
        redeploy=not no_redeploy,
        instance_tag=instance_tag,
        result_dir=result_dir,
        deploy=DeployOptions(
            igp=igp,
            metric_strategy=metric_strategy,
            constant_metric=constant_metric,
            bgp_mode=bgp_mode,
            rpki=rpki or None,
            backend=backend,
            device_profile=device_profile,
        ),
        static_validation=static_validation,
        telemetry=tuple(telemetry) if telemetry else (),
        traffic=parse_traffic_option(traffic),
    )
    session_id = start_net_env(
        start_options.scenario,
        start_options.topo_size,
        **start_options.to_start_kwargs(),
    )
    typer.echo(f"session_id={session_id}")


@env_app.command("ps")
def env_ps() -> None:
    """List running env instances, one row per deployed lab.

    Sessions are grouped by their lab instance so you can see at a glance
    how many sessions are active for each environment and how long it has
    been running.

    \b
    Columns
    -------
    ENV ID      scenario name plus instance suffix (e.g. dc_clos_a1b2c3)
    BACKEND     kathara or containerlab
    SIZE        topology size when applicable (s, m, l), — otherwise
    STATUS      running | finished
    AGE         time elapsed since the env was created
    SESSIONS    number of active sessions bound to this env
    ENDPOINT    service endpoint when available, — otherwise
    """
    from nika.runtime.factory import resolve_backend
    from nika.utils.session_store import SessionStore

    sessions = SessionStore().list_running_sessions()
    if not sessions:
        typer.echo("No running env instances.")
        return

    # Deduplicate by lab_name — one env row per distinct deployed lab.
    seen_labs: set[str] = set()
    headers = ["ENV ID", "BACKEND", "SIZE", "STATUS", "AGE", "SESSIONS", "ENDPOINT"]
    rows: list[list[str]] = []

    for item in sessions:
        lab_name: str = item.get("lab_name") or ""
        if lab_name in seen_labs:
            continue
        seen_labs.add(lab_name)

        env_id = env_id_from_lab(lab_name)
        backend = resolve_backend(item)
        size = item.get("scenario_topo_size") or "—"

        status = item.get("status", "—")
        age = human_age(item.get("created_at"))

        # Count all running sessions sharing this lab instance.
        active = sum(
            1
            for s in sessions
            if s.get("lab_name") == lab_name and s.get("status") == "running"
        )
        sessions_col = f"{active} active"

        endpoint = item.get("endpoint", "—")

        rows.append([env_id, backend, size, status, age, sessions_col, endpoint])

    typer.echo(fmt_table(headers, rows))
