"""Catalog lookups for the TUI pickers, built on existing NIKA loaders."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from nika.config import BENCHMARK_POOL_DIR, REPO_ROOT

CONFIG_DIR = REPO_ROOT / "config"


@dataclass
class AgentProfile:
    """One run-config YAML that selects an agent, provider, and model."""

    path: Path
    agent_type: str
    provider: str
    model: str
    base_url: str | None
    template: bool

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def display_path(self) -> str:
        try:
            return str(self.path.relative_to(REPO_ROOT))
        except ValueError:
            return str(self.path)


def load_profile(path: Path) -> AgentProfile:
    from nika.agents.config import resolve_agent_model
    from nika.agents.provider_env import agent_providers
    from nika.run_config.loader import load_run_config, merge_cli

    cfg = merge_cli(load_run_config(path), provider_lookup=agent_providers)
    return AgentProfile(
        path=path,
        agent_type=cfg.agent.type,
        provider=cfg.agent.provider,
        model=resolve_agent_model(cfg.agent.type, config=cfg, required=False),
        base_url=cfg.agent.base_url,
        template=path.name.endswith(".example.yaml"),
    )


def list_profiles() -> list[AgentProfile]:
    """Run configs under ``config/`` (recursively): user copies first, then shipped templates."""
    profiles: list[AgentProfile] = []
    paths = sorted(
        CONFIG_DIR.rglob("*.yaml"),
        key=lambda p: (
            p.name.endswith(".example.yaml"),
            p != CONFIG_DIR / "nika.yaml",
            p.relative_to(CONFIG_DIR).as_posix(),
        ),
    )
    for path in paths:
        try:
            profiles.append(load_profile(path))
        except (OSError, ValueError, yaml.YAMLError):
            continue
    return profiles


@dataclass
class Task:
    """A task label accepted by ``nika agent run --problem``."""

    label: str
    scenario: str
    failure: str
    topo_size: str
    domain: str
    description: str
    presets: list[dict[str, Any]] = field(default_factory=list)


class TaskCatalog:
    """Distinct task labels from the example-case matrix, loaded once in the background."""

    def __init__(self) -> None:
        self._tasks: list[Task] | None = None
        self.error: str | None = None
        self.source = ""
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._load, name="nika-tui-tasks", daemon=True).start()

    @property
    def ready(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: float | None = None) -> list[Task]:
        self.start()
        self._done.wait(timeout)
        return self._tasks or []

    def _load(self) -> None:
        from nika.workflows.case import load_example_cases

        try:
            try:
                rows = load_example_cases()
                self.source = "registered cases"
            except Exception as exc:  # noqa: BLE001 - generated cases need Docker for some labs
                rows = load_example_cases(BENCHMARK_POOL_DIR)
                self.source = "working pool"
                self.error = f"Generated cases unavailable ({type(exc).__name__}); showing the working pool."
            self._tasks = _group_tasks(rows)
        except Exception as exc:  # noqa: BLE001 - record load error for TUI
            self.error = f"Could not load tasks: {exc}"
            self._tasks = []
        finally:
            self._done.set()


def _group_tasks(rows: list[dict[str, Any]]) -> list[Task]:
    from nika.failures.registry import get_failure_class
    from nika.net_env.net_env_pool import scenario_requires_topo_size
    from nika.workflows.benchmark.task_label import format_task_label
    from nika.workflows.case import DEPLOY_KEYS

    tasks: dict[str, Task] = {}
    for row in rows:
        size = (
            row.get("topo_size")
            if scenario_requires_topo_size(row["scenario"])
            else None
        )
        # agent run --problem deploys scenario defaults; skip ISP option variants.
        if any(
            row.get(key) not in (None, "") for key in DEPLOY_KEYS if key != "topo_size"
        ):
            continue
        try:
            label = format_task_label(row["scenario"], row["failure"], size)
        except ValueError:
            continue
        task = tasks.get(label)
        if task is None:
            cls = get_failure_class(row["failure"])
            domain = getattr(cls, "failure_domain", None) or ""
            task = tasks[label] = Task(
                label=label,
                scenario=row["scenario"],
                failure=row["failure"],
                topo_size=size or "",
                domain=str(getattr(domain, "value", domain)),
                description=" ".join(
                    str(getattr(cls, "description", "") or "").split()
                ),
            )
        task.presets.append(row)
    return sorted(tasks.values(), key=lambda t: t.label)


def running_sessions() -> list[dict[str, Any]]:
    from nika.execution.sessions import list_sessions

    try:
        return list_sessions(running_only=True)
    except Exception:  # noqa: BLE001 - TUI falls back to empty session list
        return []


def session_hosts(session_id: str) -> list[str]:
    from nika.execution.containers import list_session_containers

    _, _, containers = list_session_containers(session_id)
    return sorted({str(c.get("name")) for c in containers if c.get("name")})


def releases() -> list[str]:
    from nika.release.catalog import list_releases

    return list(reversed(list_releases()))
