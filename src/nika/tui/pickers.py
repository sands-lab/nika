"""Interactive pickers and endpoint-probe views for the NIKA TUI."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Protocol

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from nika.agents.endpoint_probe import (
    AUTH_FAILED,
    MODEL_NOT_LISTED,
    NO_CREDENTIALS,
    OK,
    ProbeResult,
    probe_endpoint,
)
from nika.cli.prompts import choose
from nika.cli.utils import env_id_from_lab
from nika.tui.data import (
    AgentProfile,
    Task,
    list_profiles,
    releases,
    running_sessions,
    session_hosts,
)
from nika.tui.forms import _UNSET, Form, ParamProvider, pick_option
from nika.utils.session_artifacts import FAILURE_NAMES_KEY

_SIZES = [("s", "s  small"), ("m", "m  medium"), ("l", "l  large")]
_ACCENT = "#5fafff"


def probe_badge(result: ProbeResult | None) -> tuple[str, str]:
    """Short status text and rich style for an endpoint probe."""
    if result is None:
        return "… checking", "grey50"
    latency = f" {result.latency_ms:.0f}ms" if result.latency_ms else ""
    match result.status:
        case "ok":
            return f"● up{latency}", "green"
        case "model_not_listed":
            return f"● up{latency}, model not listed", "yellow"
        case "no_credentials":
            return "○ no credentials", "yellow"
        case "auth_failed":
            return "✗ auth rejected", "red"
        case "unreachable":
            return "✗ unreachable", "red"
    return "✗ error", "red"


def credential_hint(provider: str) -> str:
    return {
        "openai": "OPENAI_API_KEY in .env",
        "anthropic": "ANTHROPIC_API_KEY in .env",
        "deepseek": "DEEPSEEK_API_KEY in .env",
        "custom": "agent.base_url in the profile (and NIKA_CUSTOM_API_KEY in .env if needed)",
    }.get(provider, ".env credentials")


def session_line(session: dict[str, Any]) -> str:
    failures = session.get(FAILURE_NAMES_KEY) or []
    failure = "+".join(map(str, failures)) if failures else "no failure"
    agent = session.get("agent_type") or "no agent"
    return f"{session.get('session_id', '—'):<28} {env_id_from_lab(session.get('lab_name')):<24} {failure:<30} {agent}"


def probe_profile(profile: AgentProfile) -> ProbeResult:
    try:
        return probe_endpoint(
            profile.provider, profile.model, base_url=profile.base_url, timeout=6.0
        )
    except Exception as exc:  # noqa: BLE001 - report probe error in status
        return ProbeResult(profile.provider, profile.model, "", "error", str(exc))


def profiles_table(
    probes: dict[Path, ProbeResult | None],
    active_profile: AgentProfile | None,
    profiles: list[AgentProfile],
) -> Table:
    table = Table(box=None, header_style="bold grey70", pad_edge=False, expand=False)
    for column in ("", "PROFILE", "AGENT", "PROVIDER / MODEL", "ENDPOINT"):
        table.add_column(column)
    for p in profiles:
        badge, style = probe_badge(probes.get(p.path))
        active = active_profile is not None and p.path == active_profile.path
        name = Text(p.display_path, style="bold" if active else "")
        if p.template:
            name.append("  template", style="grey50")
        table.add_row(
            Text("▶" if active else " ", style=_ACCENT),
            name,
            p.agent_type,
            f"{p.provider}/{p.model or '—'}",
            Text(badge, style=style),
        )
    return table


def probe_all_profiles(
    console: Console,
    probes: dict[Path, ProbeResult | None],
    active_profile: AgentProfile | None,
    profiles: list[AgentProfile],
    *,
    show: bool,
    probe_fn: Callable[[AgentProfile], ProbeResult] = probe_profile,
) -> None:
    """Probe every profile endpoint in parallel, optionally as a live table."""
    todo = [p for p in profiles if probes.get(p.path) is None]
    if not todo:
        if show:
            console.print(profiles_table(probes, active_profile, profiles))
        return
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(probe_fn, p): p for p in todo}
        if show:
            with Live(
                profiles_table(probes, active_profile, profiles),
                console=console,
                refresh_per_second=8,
            ) as live:
                for future in as_completed(futures):
                    probes[futures[future].path] = future.result()
                    live.update(profiles_table(probes, active_profile, profiles))
        else:
            with console.status(f"Checking {len(todo)} endpoints…", spinner="dots"):
                for future in as_completed(futures):
                    probes[futures[future].path] = future.result()


def probe_panel(profile: AgentProfile, result: ProbeResult) -> Panel:
    badge, style = probe_badge(result)
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="grey62")
    grid.add_column()
    grid.add_row("profile", profile.display_path)
    grid.add_row("agent", profile.agent_type)
    grid.add_row("model", f"{profile.provider} / {profile.model or '—'}")
    grid.add_row("endpoint", result.endpoint or "—")
    grid.add_row("status", Text(f"{badge}  {result.detail}", style=style))
    if result.status in (MODEL_NOT_LISTED,) and result.models:
        grid.add_row(
            "served",
            ", ".join(result.models[:8]) + (" …" if len(result.models) > 8 else ""),
        )
    if result.status == NO_CREDENTIALS:
        grid.add_row("fix", credential_hint(profile.provider))
    if result.status == AUTH_FAILED:
        grid.add_row("fix", f"Check {credential_hint(profile.provider)}")
    return Panel(
        grid,
        title="endpoint check",
        title_align="left",
        border_style=style,
        expand=False,
    )


def endpoint_gate(
    console: Console,
    probes: dict[Path, ProbeResult | None],
    profile: AgentProfile,
    *,
    probe_fn: Callable[[AgentProfile], ProbeResult] = probe_profile,
) -> bool:
    """Probe *profile* and ask before running against a broken endpoint."""
    result = probes.get(profile.path)
    if result is None:
        with console.status(f"Checking {profile.provider} endpoint…", spinner="dots"):
            result = probe_fn(profile)
        probes[profile.path] = result
    console.print(probe_panel(profile, result))
    if result.status == OK:
        return True
    picked = choose(
        "The endpoint check did not pass. Continue anyway?",
        [("no", "No, go back"), ("yes", "Yes, run anyway")],
    )
    return picked == "yes"


def pick_task(
    tasks: list[Task],
    *,
    current: str | None = None,
    query: str = "",
) -> Task | None:
    if not tasks:
        return None
    if query:
        exact = [t for t in tasks if t.label == query]
        if exact:
            return exact[0]
        words = query.casefold().split()
        tasks = [
            t
            for t in tasks
            if all(
                w in f"{t.label} {t.domain} {t.description}".casefold() for w in words
            )
        ] or tasks
    width = min(max(len(t.label) for t in tasks), 48)
    choices = [
        (t, f"{t.label:<{width}}  {t.domain[:31]:<31}  {t.description[:80]}")
        for t in tasks
    ]
    default = next((t for t in tasks if t.label == current), None)
    return choose(
        f"Choose a task  ({len(tasks)} tasks · type to search label, domain, or symptom)",
        choices,
        default=default,
    )


def pick_failure(
    form: Form,
    param: Any,
    current: Any,
    *,
    pick_fn: Callable[..., Any] = pick_option,
) -> Any:
    from nika.failures.registry import failure_names, get_failure_class

    choices = []
    for name in sorted(failure_names()):
        cls = get_failure_class(name)
        desc = " ".join(str(getattr(cls, "description", "") or "").split())
        choices.append((name, f"{name:<40} {desc[:80]}"))
    value = pick_fn(
        "Choose a failure",
        choices,
        current[0] if isinstance(current, list) and current else current,
    )
    if value is None or value is _UNSET:
        return value
    many = getattr(param, "multiple", False) or param.nargs == -1
    return [value] if many else value


def pick_scenario(
    form: Form,
    param: Any,
    current: Any,
    *,
    pick_fn: Callable[..., Any] = pick_option,
) -> Any:
    from nika.net_env.net_env_pool import (
        list_all_net_envs,
        resolve_scenario_topo_size,
        scenario_requires_topo_size,
    )

    choices = [
        (
            name,
            f"{name:<28} {', '.join(spec.supported_backends):<22} {'sizes s/m/l' if scenario_requires_topo_size(name) else ''}",
        )
        for name, spec in sorted(list_all_net_envs().items())
    ]
    value = pick_fn(
        "Choose a network scenario",
        choices,
        current[0] if isinstance(current, list) and current else current,
    )
    if value is None or value is _UNSET:
        return value
    sized = any(p.name == "size" for p in form.command.params)
    if sized and not form.values.get("size"):
        try:
            size = resolve_scenario_topo_size(value, None)
        except ValueError:
            size = pick_fn(f"{value} topology size", _SIZES, custom=False)
        if isinstance(size, str):
            form.values["size"] = size
    return [value] if getattr(param, "multiple", False) else value


def pick_host(
    console: Console,
    session_id: str | None,
    current: Any,
    *,
    pick_session_fn: Callable[[], str | None],
    pick_fn: Callable[..., Any] = pick_option,
) -> Any:
    sid = session_id or pick_session_fn()
    if not sid:
        return None
    try:
        with console.status("Listing lab hosts…", spinner="dots"):
            hosts = session_hosts(sid)
    except Exception as exc:  # noqa: BLE001 - display host lookup error in TUI
        console.print(f"[red]{escape(str(exc))}[/]")
        return None
    return pick_fn(f"Host in {sid}", [(h, h) for h in hosts], current, unset=False)


def pick_preset(
    task: Task,
    title: str,
    *,
    pick_fn: Callable[..., Any] = pick_option,
) -> Any:
    choices = [
        (
            row["task_id"],
            ", ".join(f"{k}={v}" for k, v in row["inject"].items()) or "defaults",
        )
        for row in task.presets
    ]
    return pick_fn(title, choices, custom=False, unset=False)


def pick_injection(task: Task) -> list[str] | None:
    presets = task.presets
    choices: list[tuple[Any, str]] = [
        ("default", "Default injection (NIKA picks the targets)")
    ]
    for i, row in enumerate(presets[:200]):
        params = ", ".join(f"{k}={v}" for k, v in row["inject"].items())
        choices.append((i, f"Preset  {params}"))
    if len(choices) == 1:
        return []
    picked = choose(
        f"{task.label}\n{task.description}\nChoose where to inject the fault",
        choices,
    )
    if picked is None:
        return None
    if picked == "default":
        return []
    return [f"{k}={v}" for k, v in presets[picked]["inject"].items()]


def pick_session(
    console: Console,
    *,
    current: str | None = None,
    on_sessions: Callable[[list[dict[str, Any]]], None] | None = None,
) -> str | None:
    with console.status("Listing sessions…", spinner="dots"):
        sessions = running_sessions()
    if on_sessions is not None:
        on_sessions(sessions)
    if not sessions:
        console.print(
            "[yellow]No running sessions.[/] Start one with [bold]/run[/], [bold]/lab[/], or [bold]/tasks[/]."
        )
        return None
    if len(sessions) == 1 and current is None:
        return sessions[0]["session_id"]
    choices = [(s["session_id"], session_line(s)) for s in sessions]
    return choose("Choose a running session", choices, default=current)


def pick_release(
    current: Any = None,
    *,
    pick_fn: Callable[..., Any] = pick_option,
) -> Any:
    choices = [(v, v) for v in releases()]
    return pick_fn("Choose a benchmark release", choices, current)


def pick_profile(
    console: Console,
    probes: dict[Path, ProbeResult | None],
    active_profile: AgentProfile | None,
    *,
    current: Any = None,
    title: str = "Choose an agent profile",
    probe_all_fn: Callable[[list[AgentProfile]], None],
) -> AgentProfile | None:
    profiles = list_profiles()
    if not profiles:
        console.print("[yellow]No run configs under config/.[/]")
        return None
    probe_all_fn(profiles)
    choices = []
    for p in profiles:
        badge, _ = probe_badge(probes.get(p.path))
        kind = "template" if p.template else "config"
        choices.append(
            (
                p,
                f"{p.name:<30} {kind:<8} {p.agent_type:<16} {p.provider + '/' + p.model:<38} {badge}",
            )
        )
    default = next(
        (
            p
            for p in profiles
            if current
            and (str(p.path) == str(current) or p.display_path == str(current))
        ),
        next(
            (p for p in profiles if active_profile and p.path == active_profile.path),
            None,
        ),
    )
    return choose(f"{title}  (endpoint status is live)", choices, default=default)


class PickerHost(Protocol):
    def pick(
        self,
        title: str,
        choices: list[tuple[Any, str]],
        current: Any = None,
        *,
        custom: bool = True,
        unset: bool = True,
    ) -> Any: ...
    def pick_task(self, current: str | None = None, query: str = "") -> Task | None: ...
    def pick_session(self, current: str | None = None) -> str | None: ...
    def pick_release(self, current: Any = None) -> Any: ...
    def _pick_profile_value(self, current: Any) -> Any: ...
    def _pick_failure(self, form: Form, param: Any, current: Any) -> Any: ...
    def _pick_scenario(self, form: Form, param: Any, current: Any) -> Any: ...
    def _pick_host(self, session_id: str | None, current: Any) -> Any: ...
    def _pick_task_id(self) -> Any: ...


def resolve_param_provider(
    host: PickerHost, form: Form, param: Any
) -> ParamProvider | None:
    """Return a specialized picker callback for a CLI option, or ``None``."""
    name = param.name
    path = form.path
    if name == "run_config":
        return lambda f, p, c: host._pick_profile_value(c)
    if name == "session_id":
        if getattr(param, "multiple", False):
            return None
        return lambda f, p, c: host.pick_session(c) or None
    if name == "failure" and path == ["agent", "run"]:
        return lambda f, p, c: t.label if (t := host.pick_task(c)) else None
    if name in ("failure", "failures"):
        return host._pick_failure
    if name in ("scenario", "env") or (name == "name" and path == ["env", "run"]):
        return host._pick_scenario
    if name == "size":
        return lambda f, p, c: host.pick("Topology size", _SIZES, c, custom=False)
    if name == "host" and path == ["exec"]:
        return lambda f, p, c: host._pick_host(f.values.get("session_id"), c)
    if name == "agent_type":
        from nika.agents.registry import BUILTIN_AGENTS

        agent_types = tuple(
            sorted(spec.id for spec in BUILTIN_AGENTS if spec.id != "mock")
        )
        return lambda f, p, c: host.pick("Agent type", [(a, a) for a in agent_types], c)
    if name == "llm_provider":
        from nika.run_config.providers import SUPPORTED_PROVIDERS

        return lambda f, p, c: host.pick(
            "LLM provider", [(a, a) for a in SUPPORTED_PROVIDERS], c
        )
    if name == "reasoning_effort":
        from agent.runtime.contract import REASONING_EFFORT_LEVELS

        return lambda f, p, c: host.pick(
            "Reasoning effort", [(a, a) for a in REASONING_EFFORT_LEVELS], c
        )
    if name == "release":
        return lambda f, p, c: host.pick_release(c)
    if name == "split":
        return lambda f, p, c: host.pick("Split", [("dev", "dev"), ("test", "test")], c)
    if name == "task_id" and path == ["case", "run"]:
        return lambda f, p, c: host._pick_task_id()
    return None
