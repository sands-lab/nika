"""Slash-command handlers for the interactive NIKA TUI."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.styles import Style
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from nika.cli.prompts import choose
from nika.run_config.loader import resolve_run_config_path
from nika.tui import pickers
from nika.tui.data import AgentProfile, Task, list_profiles, load_profile
from nika.tui.forms import _HIDDEN_PARAMS, _LAZY_HELP, Form, _short_help
from nika.tui.pickers import _ACCENT

if TYPE_CHECKING:
    from nika.tui.app import NikaTui

_CLI_ALIASES = {
    "run": ["agent", "run"],
    "tasks": ["case", "browse"],
    "agents": ["agent", "list"],
    "check": ["agent", "check"],
    "sessions": ["session", "ps"],
    "lab": ["env", "run"],
    "inject": ["failure", "inject"],
    "shell": ["exec"],
    "bench": ["benchmark", "run"],
}


@dataclass
class SlashCommand:
    name: str
    help: str
    handler: Callable[[list[str]], None]
    usage: str = ""
    group: str = "Guided"


class SlashCompleter(Completer):
    def __init__(self, tui: NikaTui) -> None:
        self.tui = tui

    def get_completions(self, document, complete_event) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        parts = text[1:].split(" ")
        word = parts[-1]
        if len(parts) == 1:
            for name, cmd in self.tui.commands.items():
                if name.startswith(word):
                    yield Completion(
                        f"/{name}",
                        start_position=-len(text),
                        display=f"/{name}",
                        display_meta=cmd.help,
                    )
            return
        name = parts[0]
        if name in ("run", "tasks") and len(parts) == 2 and self.tui.tasks.ready:
            matches = [t for t in self.tui.tasks.wait() if word in t.label]
            for task in matches[:200]:
                yield Completion(
                    task.label,
                    start_position=-len(word),
                    display_meta=task.domain or task.failure,
                )
            return
        if name == "use" and len(parts) == 2:
            for profile in list_profiles():
                if profile.display_path.startswith(word) or profile.name.startswith(
                    word
                ):
                    yield Completion(
                        profile.display_path,
                        start_position=-len(word),
                        display_meta=f"{profile.agent_type} · {profile.provider}/{profile.model}",
                    )
            return
        if name not in self.tui.cli_groups:
            return
        command = self.tui.cli_command([name])
        tokens = [p for p in parts[1:-1] if p]
        if command is not None and hasattr(command, "list_commands") and not tokens:
            for sub in self.tui.subcommands(command):
                if sub.startswith(word):
                    help_text = self.tui.cli_command([name, sub])
                    yield Completion(
                        sub,
                        start_position=-len(word),
                        display_meta=_short_help(help_text),
                    )
            return
        if word.startswith("-"):
            leaf = self.tui.cli_command([name, *tokens[:1]]) if tokens else command
            if leaf is None or hasattr(leaf, "list_commands"):
                return
            for param in leaf.params:
                if param.param_type_name != "option" or param.name in _HIDDEN_PARAMS:
                    continue
                for opt in [*param.opts, *param.secondary_opts]:
                    if opt.startswith(word) and opt.startswith("--"):
                        yield Completion(
                            opt,
                            start_position=-len(word),
                            display_meta=(param.help or "")[:80],
                        )


def build_commands(tui: NikaTui) -> dict[str, SlashCommand]:
    """Build the slash-command registry for *tui*."""
    guided = [
        SlashCommand(
            "run",
            "Run an agent on a benchmark task (guided)",
            tui.cmd_run,
            "[TASK_LABEL]",
        ),
        SlashCommand(
            "tasks", "Browse and search benchmark tasks", tui.cmd_tasks, "[FILTER]"
        ),
        SlashCommand(
            "agents", "Agent profiles with live endpoint status", tui.cmd_agents
        ),
        SlashCommand(
            "use", "Switch the active agent profile", tui.cmd_use, "[RUN_CONFIG]"
        ),
        SlashCommand(
            "check",
            "Check that the active endpoint and model are up",
            tui.cmd_check,
        ),
        SlashCommand(
            "sessions",
            "Running sessions and what you can do with them",
            tui.cmd_sessions,
        ),
        SlashCommand(
            "lab",
            "Deploy a network scenario without a fault",
            tui.cmd_lab,
            "[SCENARIO]",
        ),
        SlashCommand(
            "inject", "Inject a failure into a running session", tui.cmd_inject
        ),
        SlashCommand(
            "shell", "Interactive shell on a lab host (nika exec)", tui.cmd_shell
        ),
        SlashCommand("bench", "Run or list frozen benchmark releases", tui.cmd_bench),
    ]
    cli = [
        SlashCommand(name, _LAZY_HELP[name], tui.cli_handler(name), "[ARGS]", "CLI")
        for name in tui.cli_groups
    ]
    meta = [
        SlashCommand(
            "home",
            "Show the home screen",
            lambda _: tui.home(animate=True),
            group="TUI",
        ),
        SlashCommand(
            "help",
            "List commands, or `/help CMD` for CLI help",
            tui.cmd_help,
            "[CMD]",
            "TUI",
        ),
        SlashCommand(
            "clear", "Clear the screen", lambda _: tui.console.clear(), group="TUI"
        ),
        SlashCommand("quit", "Leave the NIKA shell", tui.cmd_quit, group="TUI"),
    ]
    return {c.name: c for c in [*guided, *cli, *meta]}


def cmd_run(tui: NikaTui, args: list[str]) -> None:
    if args and args[0].startswith("-"):
        tui.run_cli(["agent", "run", *args])
        return
    task = tui.pick_task(query=" ".join(args))
    if task is None:
        return
    run_task(tui, task)


def run_task(tui: NikaTui, task: Task) -> None:
    sets = pickers.pick_injection(task)
    if sets is None:
        return
    profile = tui.pick_profile(title=f"Which agent should troubleshoot {task.label}?")
    if profile is None or not tui._endpoint_gate(profile):
        return
    form = Form(
        ["agent", "run"],
        tui.cli_command(["agent", "run"]),
        {"failure": task.label, "run_config": profile.display_path, "sets": sets},
    )
    argv = tui.edit_form(
        form, f"Run {profile.agent_type} ({profile.model}) on {task.label}"
    )
    if argv:
        tui.run_cli(argv)


def cmd_tasks(tui: NikaTui, args: list[str]) -> None:
    task = tui.pick_task(query=" ".join(args))
    if task is None:
        return
    tui.console.print(
        Panel(
            Text.assemble(
                (task.label, "bold"),
                "\n",
                (
                    f"scenario {task.scenario}  ·  failure {task.failure}  ·  {task.domain}\n",
                    "grey62",
                ),
                task.description,
                (f"\n{len(task.presets)} injection preset(s)", "grey50"),
            ),
            border_style=_ACCENT,
            expand=False,
        )
    )
    action = choose(
        "What next?",
        [
            ("run", "▶ Run an agent on this task"),
            (
                "lab",
                "⚑ Start the lab with this fault, no agent (troubleshoot it yourself)",
            ),
            ("describe", "ⓘ Describe the failure"),
            ("cli", "⌘ Show the CLI command"),
        ],
    )
    if action == "run":
        run_task(tui, task)
    elif action == "lab" and task.presets:
        task_id = tui._pick_preset(task, "Choose an injection preset")
        if isinstance(task_id, str):
            tui.run_cli(["case", "run", task_id])
    elif action == "describe":
        tui.run_cli(["failure", "describe", task.failure])
    elif action == "cli":
        run_config = tui.profile.display_path if tui.profile else "config/nika.yaml"
        tui.console.print(
            f"nika agent run --run-config {run_config} --problem {task.label}",
            style="bold",
            soft_wrap=True,
        )


def cmd_agents(tui: NikaTui, args: list[str]) -> None:
    del args
    profiles = list_profiles()
    if not profiles:
        tui.console.print(
            "[yellow]No run configs under config/. Copy config/nika.example.yaml to config/nika.yaml.[/]"
        )
        return
    for p in profiles:
        tui.probes[p.path] = None  # always re-check here
    tui._probe_all(profiles, show=True)
    tui.console.print(
        "[grey50]Templates (*.example.yaml) work as-is; copy one to config/ to customize it.[/]"
    )
    profile = tui.pick_profile(title="Pick a profile to make it active")
    if profile is not None:
        activate_profile(tui, profile)


def cmd_use(tui: NikaTui, args: list[str]) -> None:
    if not args:
        profile = tui.pick_profile(title="Switch the active agent profile")
        if profile is not None:
            activate_profile(tui, profile)
        return
    path = resolve_run_config_path(args[0])
    if not path.is_file():
        tui.console.print(f"[red]No such file: {escape(str(path))}[/]")
        return
    activate_profile(tui, load_profile(path))


def activate_profile(tui: NikaTui, profile: AgentProfile) -> None:
    tui.profile = profile
    if tui.probes.get(profile.path) is None:
        tui.probe_async(profile)
    tui.console.print(
        f"Active profile: [bold]{escape(profile.display_path)}[/]  "
        f"{escape(profile.agent_type)} · {escape(profile.provider)}/{escape(profile.model or '—')}"
    )


def cmd_check(tui: NikaTui, args: list[str]) -> None:
    profile = load_profile(resolve_run_config_path(args[0])) if args else tui.profile
    if profile is None:
        tui.console.print("[yellow]No active profile. Use /agents.[/]")
        return
    with tui.console.status(f"Checking {profile.provider} endpoint…", spinner="dots"):
        result = tui._probe(profile)
    tui.probes[profile.path] = result
    tui.console.print(tui._probe_panel(profile, result))
    tui.console.print(
        f"[grey50]CLI: nika agent check --run-config {escape(profile.display_path)}[/]"
    )


def cmd_sessions(tui: NikaTui, args: list[str]) -> None:
    del args
    sid = tui.pick_session(current="")
    if not sid:
        return
    actions = [
        ("shell", "⌨ Open a shell on a lab host"),
        ("agent", "▶ Run an agent on this session"),
        ("inject", "⚡ Inject another failure"),
        ("failures", "⚑ Show injected failures"),
        ("inspect", "ⓘ Inspect the session"),
        ("containers", "▦ List lab containers"),
        ("metrics", "∑ Evaluate (metrics)"),
        ("close", "✕ Close the session and its lab"),
    ]
    action = choose(f"Session {sid}", actions)
    if action == "shell":
        tui.cmd_shell([], session_id=sid)
    elif action == "agent":
        profile = tui.pick_profile(
            title="Which agent should troubleshoot this session?"
        )
        if profile and tui._endpoint_gate(profile):
            values = {"session_id": sid, "run_config": profile.display_path}
            argv = tui.edit_form(
                Form(["agent", "run"], tui.cli_command(["agent", "run"]), values)
            )
            if argv:
                tui.run_cli(argv)
    elif action == "inject":
        argv = tui.form_for_path(["failure", "inject"], {"session_id": sid})
        if argv:
            tui.run_cli(argv)
    elif action == "failures":
        tui.run_cli(["failure", "ps", "--session_id", sid])
    elif action == "inspect":
        tui.run_cli(["session", "inspect", "--session_id", sid])
    elif action == "containers":
        tui.run_cli(["session", "containers", "--session_id", sid])
    elif action == "metrics":
        tui.run_cli(["eval", "metrics", "--session_id", sid])
    elif action == "close":
        tui.run_cli(["session", "close", "--session_id", sid])


def cmd_lab(tui: NikaTui, args: list[str]) -> None:
    if args:
        tui.run_cli(["env", "run", *args])
        return
    argv = tui.form_for_path(["env", "run"], title="Deploy a network scenario")
    if argv:
        tui.run_cli(argv)


def cmd_inject(tui: NikaTui, args: list[str]) -> None:
    if args:
        tui.run_cli(["failure", "inject", *args])
        return
    sid = tui.pick_session()
    if not sid:
        return
    argv = tui.form_for_path(["failure", "inject"], {"session_id": sid})
    if argv:
        tui.run_cli(argv)


def cmd_shell(
    tui: NikaTui,
    args: list[str],
    *,
    session_id: str | None = None,
    style: Style | None = None,
) -> None:
    if args:
        tui.run_cli(["exec", *args])
        return
    sid = session_id or tui.pick_session()
    if not sid:
        return
    host = tui._pick_host(sid, None)
    if not isinstance(host, str):
        return
    from nika.workflows.exec.command import exec_command_in_host

    tui.console.print(
        f"[grey50]Commands run via [bold]nika exec --session_id {escape(sid)} {escape(host)} <cmd>[/bold]. "
        "Type [bold]exit[/bold] or Ctrl+D to return.[/]"
    )
    shell = PromptSession(history=InMemoryHistory(), style=style)
    while True:
        try:
            line = shell.prompt(
                [
                    ("class:host", host),
                    ("class:dim", f" @ {sid} "),
                    ("class:arrow", "$ "),
                ]
            ).strip()
        except KeyboardInterrupt:
            continue
        except EOFError:
            break
        if line in ("exit", "quit", "logout"):
            break
        if not line:
            continue
        try:
            output = exec_command_in_host(
                host=host, command=line, session_id=sid, timeout=30.0
            )
        except Exception as exc:  # noqa: BLE001 - display exec error in shell
            tui.console.print(f"[red]{escape(str(exc))}[/]")
            continue
        tui.console.print(Text(output.rstrip("\n")))


def cmd_bench(tui: NikaTui, args: list[str]) -> None:
    if args:
        tui.run_cli(["benchmark", *args])
        return
    action = choose(
        "Benchmark",
        [
            ("run", "▶ Run a frozen release with an agent"),
            ("list", "≣ List the tasks in a release"),
            ("releases", "≣ List releases"),
            ("other", "… Other benchmark commands"),
        ],
    )
    if action == "releases":
        tui.run_cli(["benchmark", "list"])
    elif action in ("run", "list"):
        release = tui.pick_release()
        if not isinstance(release, str):
            return
        split = tui.pick(
            "Split",
            [("dev", "dev   development split"), ("test", "test  held-out split")],
            custom=False,
            unset=False,
        )
        if not isinstance(split, str):
            return
        if action == "list":
            tui.run_cli(["benchmark", "list", "--release", release, "--split", split])
            return
        profile = tui.pick_profile(title=f"Which agent should run {release} ({split})?")
        if profile is None or not tui._endpoint_gate(profile):
            return
        values = {
            "release": release,
            "split": split,
            "run_config": profile.display_path,
        }
        argv = tui.edit_form(
            Form(["benchmark", "run"], tui.cli_command(["benchmark", "run"]), values),
            f"Run nika-bench {release} ({split}) with {profile.agent_type}",
        )
        if argv:
            tui.run_cli(argv)
    elif action == "other":
        argv = tui.form_for_path(["benchmark"])
        if argv:
            tui.run_cli(argv)


def cmd_help(tui: NikaTui, args: list[str]) -> None:
    if args:
        name = args[0].lstrip("/")
        target = _CLI_ALIASES.get(name, [name])
        tui.run_cli([*target, *args[1:], "--help"])
        return
    for group in ("Guided", "CLI", "TUI"):
        table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
        table.add_column(style=f"bold {_ACCENT}", no_wrap=True)
        table.add_column(style="grey62", no_wrap=True)
        table.add_column()
        for cmd in tui.commands.values():
            if cmd.group == group:
                table.add_row(f"/{cmd.name}", cmd.usage, cmd.help)
        tui.console.print(Text(group.upper(), style="bold grey50"))
        tui.console.print(table)
        tui.console.print()
    tui.console.print(
        "[grey50]CLI commands take regular arguments (`/session ps -a`), or open a form when "
        "called bare. Tab completes commands, subcommands, options, and task labels. "
        "Lines starting with `nika ` run as-is.[/]"
    )


def cmd_quit(tui: NikaTui, args: list[str]) -> None:
    del tui, args
    raise EOFError
