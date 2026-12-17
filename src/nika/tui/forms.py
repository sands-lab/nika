"""Click/Typer command-tree introspection and interactive CLI form editing."""

from __future__ import annotations

import shlex
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from prompt_toolkit import prompt as text_prompt
from rich.console import Console
from rich.markup import escape

from nika.cli.prompts import choose

_UNSET = object()
_HIDDEN_PARAMS = {"help", "install_completion", "show_completion"}

ParamProvider = Callable[["Form", Any, Any], Any]
ProviderResolver = Callable[["Form", Any], ParamProvider | None]


def _empty(value: Any) -> bool:
    return value is None or value == [] or value == ""


def _long_opt(opts: list[str]) -> str:
    return max(opts, key=len)


def _param_label(param: Any) -> str:
    if param.param_type_name == "argument":
        return param.human_readable_name.upper()
    return _long_opt(param.opts)


def _format_value(value: Any) -> str:
    if _empty(value):
        return "·"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return str(value)


def _context(command: Any) -> Any:
    # context_class keeps this working whether typer uses click or its vendored copy.
    return command.context_class(command, info_name="nika")


def _short_help(command: Any) -> str:
    if command is None:
        return ""
    try:
        return command.get_short_help_str(80)
    except Exception:  # noqa: BLE001 - fall back to empty help text
        return ""


@cache
def _lazy_help() -> dict[str, str]:
    from nika.cli.main import LAZY_COMMANDS

    return {name: spec.help for name, spec in LAZY_COMMANDS.items()}


def _lazy_cli_names() -> list[str]:
    return [name for name in _lazy_help() if name != "tui"]


@dataclass
class Form:
    """Values for one CLI command, rendered back into argv."""

    path: list[str]
    command: Any
    values: dict[str, Any] = field(default_factory=dict)

    def params(self) -> list[Any]:
        params = [
            p
            for p in self.command.params
            if p.name not in _HIDDEN_PARAMS and not getattr(p, "hidden", False)
        ]
        # Required fields first, otherwise declaration order.
        return sorted(params, key=lambda p: not p.required)

    def missing(self) -> list[Any]:
        return [
            p for p in self.params() if p.required and _empty(self.values.get(p.name))
        ]

    def argv(self) -> list[str]:
        options: list[str] = []
        arguments: list[str] = []
        for param in self.command.params:
            value = self.values.get(param.name, "")
            if _empty(value):
                continue
            if param.param_type_name == "argument":
                arguments.extend(value if isinstance(value, list) else [str(value)])
                continue
            flag = _long_opt(param.opts)
            if param.is_flag:
                if param.secondary_opts:
                    options.append(flag if value else _long_opt(param.secondary_opts))
                elif value:
                    options.append(flag)
            elif param.multiple:
                for item in value:
                    options.extend([flag, str(item)])
            else:
                options.extend([flag, str(value)])
        # Options first: some commands (exec) stop option parsing at arguments.
        return [*self.path, *options, *arguments]


class CliCommandTree:
    """Thread-safe lazy cache over the root Click/Typer command hierarchy."""

    def __init__(self) -> None:
        self._root: Any = None
        self._cache: dict[tuple[str, ...], Any] = {}
        self._lock = threading.Lock()

    def root(self) -> Any:
        if self._root is None:
            from typer.main import get_command

            from nika.cli.main import app

            self._root = get_command(app)
        return self._root

    def command(self, path: list[str]) -> Any:
        """Resolve a click command for ``nika <path>``; None when unknown."""
        key = tuple(path)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
            command = self.root()
            for name in path:
                if not hasattr(command, "get_command"):
                    command = None
                    break
                try:
                    command = command.get_command(_context(command), name)
                except Exception:  # noqa: BLE001 - treat unresolvable command as unknown
                    command = None
                if command is None:
                    break
            self._cache[key] = command
            return command

    @staticmethod
    def subcommands(group: Any) -> list[str]:
        return list(group.list_commands(_context(group)))


def ask_param(console: Console, param: Any, current: Any) -> Any:
    """Prompt the user for a free-text (or space-separated multi-value) parameter."""
    label = _param_label(param)
    many = getattr(param, "multiple", False) or param.nargs == -1
    hint = " (space-separated; quote values with spaces)" if many else ""
    if _empty(current):
        default = ""
    else:
        default = shlex.join(current) if many else str(current)
    console.print(f"[grey50]{escape(getattr(param, 'help', '') or '')}{hint}[/]")
    raw = text_prompt(f"{label}: ", default=default).strip()
    if not raw:
        return _UNSET
    return shlex.split(raw) if many else raw


def pick_option(
    title: str,
    choices: list[tuple[Any, str]],
    current: Any = None,
    *,
    custom: bool = True,
    unset: bool = True,
) -> Any:
    """Choose a value; adds 'type a value' and 'use default' entries."""
    extra: list[tuple[Any, str]] = []
    if custom:
        extra.append(("__custom__", "✎ Type a value…"))
    if unset:
        extra.append(("__unset__", "∅ Use the default"))
    picked = choose(title, [*choices, *extra], default=current)
    if picked is None:
        return None
    if picked == "__unset__":
        return _UNSET
    if picked == "__custom__":
        raw = text_prompt(f"{title}: ").strip()
        return raw or None
    return picked


def edit_param(
    console: Console,
    form: Form,
    param: Any,
    *,
    provider_for: ProviderResolver,
    pick_fn: Callable[..., Any] = pick_option,
    ask_fn: Callable[[Any, Any], Any] | None = None,
) -> Any:
    """Return a new value, ``_UNSET`` to clear it, or ``None`` to keep it."""
    current = form.values.get(param.name)
    label = _param_label(param)
    if getattr(param, "is_flag", False):
        if not param.secondary_opts:
            return _UNSET if current else True
        return pick_fn(
            f"{label}",
            [(True, f"{label}"), (False, _long_opt(param.secondary_opts))],
            current,
            custom=False,
        )
    provider = provider_for(form, param)
    if provider is not None:
        return provider(form, param, current)
    choices = getattr(param.type, "choices", None)
    if choices:
        return pick_fn(label, [(c, str(c)) for c in choices], current, custom=False)
    if ask_fn is not None:
        return ask_fn(param, current)
    return ask_param(console, param, current)


def edit_form(
    form: Form,
    title: str = "",
    *,
    edit_param_fn: Callable[[Form, Any], Any],
) -> list[str] | None:
    """Interactively edit ``form`` fields and return the rendered CLI argv."""
    last: Any = "__run__"
    help_line = (
        (form.command.help or "").strip().splitlines()[0] if form.command.help else ""
    )
    while True:
        missing = form.missing()
        preview = "nika " + shlex.join(form.argv())
        run_label = (
            f"▶ Run   {preview}"
            if not missing
            else f"▶ Run   (first set: {', '.join(_param_label(p) for p in missing)})"
        )
        choices: list[tuple[Any, str]] = [("__run__", run_label)]
        for param in form.params():
            value = _format_value(form.values.get(param.name))
            req = "*" if param.required else " "
            choices.append(
                (
                    param.name,
                    f"  {req}{_param_label(param):<30} {value:<28} {(getattr(param, 'help', '') or '')[:70]}",
                )
            )
        choices.append(("__cancel__", "✕ Cancel"))
        heading = title or f"nika {' '.join(form.path)}"
        picked = choose(
            f"{heading}\n{help_line}\nPick a field to change, then ▶ Run. (* = required)",
            choices,
            default=last,
        )
        if picked in (None, "__cancel__"):
            return None
        if picked == "__run__":
            if not missing:
                return form.argv()
            picked = missing[0].name
        last = picked
        param = next(p for p in form.params() if p.name == picked)
        value = edit_param_fn(form, param)
        if value is _UNSET:
            form.values.pop(param.name, None)
        elif value is not None:
            form.values[param.name] = value


def form_for_path(
    console: Console,
    *,
    command_fn: Callable[[list[str]], Any],
    subcommands_fn: Callable[[Any], list[str]],
    edit_form_fn: Callable[[Form, str], list[str] | None],
    path: list[str],
    values: dict[str, Any] | None = None,
    title: str = "",
) -> list[str] | None:
    """Pick a subcommand if needed, then edit its options in a form."""
    command = command_fn(path)
    if command is None:
        console.print(f"[red]Unknown command: nika {' '.join(path)}[/]")
        return None
    while hasattr(command, "list_commands"):
        subs = subcommands_fn(command)
        choices = [(s, f"{s:<12} {_short_help(command_fn([*path, s]))}") for s in subs]
        sub = choose(f"nika {' '.join(path)} — choose a subcommand", choices)
        if sub is None:
            return None
        path = [*path, sub]
        command = command_fn(path)
    form = Form(path, command, dict(values or {}))
    if not form.params():
        return form.argv()
    return edit_form_fn(form, title)
