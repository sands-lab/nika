"""Interactive NIKA shell: slash commands and guided forms over the ``nika`` CLI.

Every action runs the regular CLI in a subprocess and echoes the equivalent
``nika ...`` command, so the TUI never diverges from scripted usage.
"""

from __future__ import annotations

import difflib
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import ThreadedCompleter
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.history import FileHistory, InMemoryHistory
from prompt_toolkit.styles import Style
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from nika.agents.endpoint_probe import ProbeResult
from nika.config import runtime_dir
from nika.run_config.loader import ENV_RUN_CONFIG, resolve_run_config_path
from nika.tui import art, commands, forms, pickers
from nika.tui.commands import SlashCommand, SlashCompleter
from nika.tui.data import (
    AgentProfile,
    Task,
    TaskCatalog,
    list_profiles,
    load_profile,
    running_sessions,
)
from nika.tui.forms import CliCommandTree, Form, _lazy_cli_names
from nika.tui.pickers import _ACCENT, probe_badge

__all__ = [
    "Form",
    "NikaTui",
    "SlashCommand",
    "SlashCompleter",
    "probe_badge",
    "run_tui",
]

_EXIT_WINDOW_SEC = 2.0

_PT_STYLE = Style.from_dict(
    {
        "prompt": f"bold {_ACCENT}",
        "arrow": "#af5fff bold",
        "host": "bold ansigreen",
        "dim": "#808080",
        # Toolbar and completion menu follow the terminal theme (light or dark).
        "bottom-toolbar": "noreverse bg:default default",
        "tb.key": "#808080",
        "tb.val": "",
        "tb.ok": "ansigreen",
        "tb.warn": "ansiyellow",
        "tb.bad": "ansired",
        "tb.alert": "bold",
        "completion-menu": "bg:default default",
        "completion-menu.completion": "bg:default default",
        "completion-menu.completion.current": "bg:default default reverse",
        "completion-menu.meta.completion": "bg:default #808080",
        "completion-menu.meta.completion.current": "bg:default default reverse",
        "completion-menu.multi-column-meta": "bg:default #808080",
        "scrollbar.background": "bg:default default",
        "scrollbar.button": "bg:default default reverse",
        "scrollbar.arrow": "bg:default default",
    }
)


class NikaTui:
    def __init__(self, run_config: str | None = None) -> None:
        self.console = Console(highlight=False)
        self.tasks = TaskCatalog()
        self.probes: dict[Path, ProbeResult | None] = {}
        self.sessions: list[dict[str, Any]] | None = None
        self.profile: AgentProfile | None = None
        self._cli_tree = CliCommandTree()
        self._warned_tasks = False
        self._exit_armed_until = 0.0
        self.cli_groups = sorted(_lazy_cli_names())
        self.commands = self._build_commands()
        self._select_profile(resolve_run_config_path(run_config))

    # ------------------------------------------------------------------ setup

    def _build_commands(self) -> dict[str, SlashCommand]:
        return commands.build_commands(self)

    def _select_profile(self, path: Path) -> None:
        if not path.is_file():
            # No config/nika.yaml yet: start from the first local copy or template.
            fallback = next(iter(list_profiles()), None)
            if fallback is None:
                return
            self.console.print(
                f"[yellow]{escape(str(path))} not found; using "
                f"{escape(fallback.display_path)}. Switch with /agents.[/]"
            )
            path = fallback.path
        try:
            self.profile = load_profile(path)
        except Exception as exc:  # noqa: BLE001 - display load error in TUI
            self.profile = None
            self.console.print(
                f"[red]Could not load {escape(str(path))}: {escape(str(exc))}[/]"
            )
            return
        self.probe_async(self.profile)

    # --------------------------------------------------------------- probing

    def probe_async(self, profile: AgentProfile) -> threading.Thread:
        self.probes[profile.path] = None

        def work() -> None:
            self.probes[profile.path] = self._probe(profile)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _probe(profile: AgentProfile) -> ProbeResult:
        return pickers.probe_profile(profile)

    def refresh_sessions_async(self) -> None:
        def work() -> None:
            self.sessions = running_sessions()

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ CLI

    def root(self) -> Any:
        return self._cli_tree.root()

    def cli_command(self, path: list[str]) -> Any:
        """Resolve a click command for ``nika <path>``; None when unknown."""
        return self._cli_tree.command(path)

    def subcommands(self, group: Any) -> list[str]:
        return self._cli_tree.subcommands(group)

    def run_cli(self, argv: list[str]) -> int:
        """Run ``nika <argv>`` in a subprocess attached to this terminal."""
        self.console.print(
            Text.assemble(
                ("$ ", "grey50"),
                ("nika ", f"bold {_ACCENT}"),
                (shlex.join(argv), "bold"),
            )
        )
        start = time.monotonic()
        env = os.environ.copy()
        if self.profile is not None:
            env[ENV_RUN_CONFIG] = str(self.profile.path)
        proc = subprocess.Popen([sys.executable, "-m", "nika.cli.main", *argv], env=env)
        while True:
            try:
                code = proc.wait()
                break
            except KeyboardInterrupt:
                # The child got SIGINT too; let it shut down cleanly.
                continue
        elapsed = time.monotonic() - start
        style = "green" if code == 0 else "red"
        mark = "✓" if code == 0 else f"✗ exit {code}"
        self.console.print(Text(f"{mark} · {elapsed:.1f}s", style=style))
        self.refresh_sessions_async()
        return code

    def cli_handler(self, name: str) -> Callable[[list[str]], None]:
        def handler(args: list[str]) -> None:
            if args:
                self.run_cli([name, *args])
                return
            argv = self.form_for_path([name])
            if argv:
                self.run_cli(argv)

        return handler

    # ------------------------------------------------------------------ forms

    def form_for_path(
        self, path: list[str], values: dict[str, Any] | None = None, title: str = ""
    ) -> list[str] | None:
        """Pick a subcommand if needed, then edit its options in a form."""
        return forms.form_for_path(
            self.console,
            command_fn=self.cli_command,
            subcommands_fn=self.subcommands,
            edit_form_fn=self.edit_form,
            path=path,
            values=values,
            title=title,
        )

    def edit_form(self, form: Form, title: str = "") -> list[str] | None:
        return forms.edit_form(form, title, edit_param_fn=self.edit_param)

    def edit_param(self, form: Form, param: Any) -> Any:
        """Return a new value, _UNSET to clear it, or None to keep it."""
        return forms.edit_param(
            self.console,
            form,
            param,
            provider_for=self._provider,
            pick_fn=self.pick,
            ask_fn=self.ask,
        )

    def ask(self, param: Any, current: Any) -> Any:
        return forms.ask_param(self.console, param, current)

    def pick(
        self,
        title: str,
        choices: list[tuple[Any, str]],
        current: Any = None,
        *,
        custom: bool = True,
        unset: bool = True,
    ) -> Any:
        """Choose a value; adds 'type a value' and 'use default' entries."""
        return forms.pick_option(title, choices, current, custom=custom, unset=unset)

    def _provider(
        self, form: Form, param: Any
    ) -> Callable[[Form, Any, Any], Any] | None:
        return pickers.resolve_param_provider(self, form, param)

    # ---------------------------------------------------------------- pickers

    def pick_task(self, current: str | None = None, query: str = "") -> Task | None:
        return pickers.pick_task(self._load_tasks(), current=current, query=query)

    def _load_tasks(self) -> list[Task]:
        if not self.tasks.ready:
            with self.console.status("Loading the task catalog…", spinner="dots"):
                self.tasks.wait()
        if self.tasks.error and not self._warned_tasks:
            self._warned_tasks = True
            self.console.print(f"[yellow]{escape(self.tasks.error)}[/]")
        return self.tasks.wait()

    def _pick_failure(self, form: Form, param: Any, current: Any) -> Any:
        return pickers.pick_failure(form, param, current, pick_fn=self.pick)

    def _pick_scenario(self, form: Form, param: Any, current: Any) -> Any:
        return pickers.pick_scenario(form, param, current, pick_fn=self.pick)

    def _pick_host(self, session_id: str | None, current: Any) -> Any:
        return pickers.pick_host(
            self.console,
            session_id,
            current,
            pick_session_fn=self.pick_session,
            pick_fn=self.pick,
        )

    def _pick_task_id(self) -> Any:
        task = self.pick_task()
        if task is None:
            return None
        return self._pick_preset(task, f"{task.label} — choose an injection preset")

    def _pick_preset(self, task: Task, title: str) -> Any:
        return pickers.pick_preset(task, title, pick_fn=self.pick)

    def pick_session(self, current: str | None = None) -> str | None:
        return pickers.pick_session(
            self.console,
            current=current,
            on_sessions=lambda items: setattr(self, "sessions", items),
        )

    def pick_release(self, current: Any = None) -> Any:
        return pickers.pick_release(current, pick_fn=self.pick)

    def _pick_profile_value(self, current: Any) -> Any:
        profile = self.pick_profile(current)
        return profile.display_path if profile else None

    def pick_profile(
        self, current: Any = None, title: str = "Choose an agent profile"
    ) -> AgentProfile | None:
        return pickers.pick_profile(
            self.console,
            self.probes,
            self.profile,
            current=current,
            title=title,
            probe_all_fn=lambda items: self._probe_all(items, show=False),
        )

    def _probe_all(self, profiles: list[AgentProfile], *, show: bool) -> None:
        pickers.probe_all_profiles(
            self.console,
            self.probes,
            self.profile,
            profiles,
            show=show,
            probe_fn=self._probe,
        )

    # ---------------------------------------------------------- slash commands

    def cmd_run(self, args: list[str]) -> None:
        commands.cmd_run(self, args)

    def _endpoint_gate(self, profile: AgentProfile) -> bool:
        return pickers.endpoint_gate(
            self.console, self.probes, profile, probe_fn=self._probe
        )

    def _probe_panel(self, profile: AgentProfile, result: ProbeResult) -> Panel:
        return pickers.probe_panel(profile, result)

    def cmd_tasks(self, args: list[str]) -> None:
        commands.cmd_tasks(self, args)

    def cmd_agents(self, args: list[str]) -> None:
        commands.cmd_agents(self, args)

    def cmd_use(self, args: list[str]) -> None:
        commands.cmd_use(self, args)

    def cmd_check(self, args: list[str]) -> None:
        commands.cmd_check(self, args)

    def cmd_sessions(self, args: list[str]) -> None:
        commands.cmd_sessions(self, args)

    def cmd_lab(self, args: list[str]) -> None:
        commands.cmd_lab(self, args)

    def cmd_inject(self, args: list[str]) -> None:
        commands.cmd_inject(self, args)

    def cmd_shell(self, args: list[str], session_id: str | None = None) -> None:
        commands.cmd_shell(self, args, session_id=session_id, style=_PT_STYLE)

    def cmd_bench(self, args: list[str]) -> None:
        commands.cmd_bench(self, args)

    def cmd_help(self, args: list[str]) -> None:
        commands.cmd_help(self, args)

    def cmd_quit(self, args: list[str]) -> None:
        commands.cmd_quit(self, args)

    # ------------------------------------------------------------------- home

    def home(self, *, animate: bool) -> None:
        diagram = art.diagram_of_the_day()
        if self.sessions is None:
            self.refresh_sessions_async()
        self.tasks.start()

        def frame(lit: int | None) -> Group:
            return self._home_frame(diagram, lit)

        if animate and self.console.is_terminal:
            with Live(frame(0), console=self.console, refresh_per_second=20) as live:
                for lit in range(1, len(diagram.path) + 2):
                    time.sleep(0.28)
                    live.update(frame(lit))
                # Give the endpoint probe a moment so the panel shows a result.
                deadline = time.monotonic() + 2.5
                while (
                    time.monotonic() < deadline
                    and self.profile
                    and self.probes.get(self.profile.path) is None
                ):
                    time.sleep(0.1)
                live.update(frame(None))
        else:
            self.console.print(frame(None))

    def _home_frame(self, diagram: art.Diagram, lit: int | None) -> Group:
        picture = art.render_diagram(diagram, lit)
        if lit is None:
            picture.append(f"\n\n✗ {diagram.incident}", style="red")
        diagram_panel = Panel(
            picture,
            title=f"[bold]diagram of the day[/] · {diagram.scenario}",
            subtitle=f"[grey50]{diagram.title}[/]",
            border_style="#af5fff",
            padding=(1, 2),
        )
        status = Table.grid(padding=(0, 2))
        status.add_column(style="grey62", no_wrap=True)
        status.add_column()
        if self.profile:
            probe = self.probes.get(self.profile.path)
            badge, style = probe_badge(probe)
            status.add_row("profile", self.profile.display_path)
            status.add_row("agent", self.profile.agent_type)
            status.add_row(
                "model", f"{self.profile.provider} / {self.profile.model or '—'}"
            )
            endpoint = Text(badge, style=style)
            if probe is not None and not probe.ok and probe.detail:
                endpoint.append(f"\n{probe.detail}", style="grey50")
            status.add_row("endpoint", endpoint)
        else:
            status.add_row("profile", Text("none — run /agents", style="yellow"))
        sessions = "…" if self.sessions is None else str(len(self.sessions))
        status.add_row("sessions", f"{sessions} running")
        status.add_row(
            "tasks",
            f"{len(self.tasks.wait(0))} labels" if self.tasks.ready else "loading…",
        )
        status.add_row("", "")
        for name, text in (
            ("/run", "run an agent on a task"),
            ("/tasks", "browse benchmark tasks"),
            ("/agents", "profiles + endpoint health"),
            ("/sessions", "running labs"),
            ("/help", "everything else"),
        ):
            status.add_row(
                Text(name, style=f"bold {_ACCENT}"), Text(text, style="grey70")
            )
        status_panel = Panel(
            status, title="[bold]workspace[/]", border_style=_ACCENT, padding=(1, 2)
        )
        body = Table.grid(padding=(0, 1))
        if self.console.width >= 96:
            body.add_column()
            body.add_column()
            body.add_row(diagram_panel, status_panel)
        else:
            body.add_column()
            body.add_row(diagram_panel)
            body.add_row(status_panel)
        return Group(Text(), art.logo(), Text(), body, Text())

    # ------------------------------------------------------------------- loop

    def toolbar(self) -> StyleAndTextTuples:
        parts: StyleAndTextTuples = [("class:tb.key", " ◆ ")]
        if self.profile:
            result = self.probes.get(self.profile.path)
            badge, style = probe_badge(result)
            cls = {"green": "tb.ok", "yellow": "tb.warn", "red": "tb.bad"}.get(
                style, "tb.key"
            )
            parts += [
                ("class:tb.val", f"{self.profile.name} "),
                ("class:tb.key", "│ "),
                (
                    "class:tb.val",
                    f"{self.profile.agent_type} · {self.profile.provider}/{self.profile.model or '—'} ",
                ),
                (f"class:{cls}", f"{badge} "),
            ]
        else:
            parts.append(("class:tb.warn", "no profile — /agents "))
        sessions = "…" if self.sessions is None else str(len(self.sessions))
        parts += [("class:tb.key", "│ sessions "), ("class:tb.val", f"{sessions} ")]
        tasks = str(len(self.tasks.wait(0))) if self.tasks.ready else "…"
        parts += [("class:tb.key", "│ tasks "), ("class:tb.val", f"{tasks} ")]
        if time.monotonic() < self._exit_armed_until:
            parts += [("class:tb.alert", "│ Press Ctrl+C again to exit")]
        else:
            parts += [
                ("class:tb.key", "│ / commands · Tab complete · Ctrl+C twice to quit")
            ]
        return parts

    def run(self) -> None:
        from nika.utils.logger import set_console_events

        # Lifecycle events print from CLI subprocesses, not from background loaders.
        set_console_events(False)
        self.tasks.start()
        self.refresh_sessions_async()
        self.home(animate=True)
        session = PromptSession(
            history=_history(),
            completer=ThreadedCompleter(SlashCompleter(self)),
            complete_while_typing=True,
            bottom_toolbar=self.toolbar,
            refresh_interval=0.5,
            style=_PT_STYLE,
        )
        while True:
            try:
                line = session.prompt(
                    [("class:prompt", "nika"), ("class:arrow", " ❯ ")]
                )
            except KeyboardInterrupt:
                # First Ctrl+C clears the line; a second one within the window quits.
                if time.monotonic() < self._exit_armed_until:
                    break
                self._exit_armed_until = time.monotonic() + _EXIT_WINDOW_SEC
                continue
            except EOFError:
                break
            self._exit_armed_until = 0.0
            try:
                self.dispatch(line)
            except KeyboardInterrupt:
                self.console.print("[grey50]Cancelled.[/]")
            except EOFError:
                break
            except Exception as exc:  # noqa: BLE001 - keep the shell alive
                self.console.print(f"[red]{type(exc).__name__}: {escape(str(exc))}[/]")
        self.console.print(
            "[grey50]Bye. Every action above is also a plain `nika` command.[/]"
        )

    def dispatch(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            words = shlex.split(line)
        except ValueError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/]")
            return
        if words[0] == "nika":
            self.run_cli(words[1:])
            return
        if not line.startswith("/"):
            self.console.print(
                "Commands start with [bold]/[/]. Try [bold]/help[/] or [bold]/run[/]."
            )
            return
        name, args = words[0][1:], words[1:]
        command = self.commands.get(name)
        if command is None:
            prefixed = [c for c in self.commands if c.startswith(name)]
            if len(prefixed) == 1:
                command = self.commands[prefixed[0]]
        if command is None:
            close = [c for c in self.commands if c.startswith(name)]
            close = close or difflib.get_close_matches(name, self.commands, n=3)
            hint = (
                f" Did you mean {', '.join('/' + c for c in close)}?" if close else ""
            )
            self.console.print(f"[red]Unknown command /{escape(name)}.[/]{hint}")
            return
        command.handler(args)


def _history() -> Any:
    try:
        path = runtime_dir() / "tui_history"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        return FileHistory(str(path))
    except OSError:
        return InMemoryHistory()


def run_tui(run_config: str | None = None) -> None:
    NikaTui(run_config).run()
