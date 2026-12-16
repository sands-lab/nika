"""Load and merge NIKA run configuration (CLI > YAML > defaults)."""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import yaml

from nika import config as _paths
from nika.config import read_run_config_yaml, runtime_dir
from nika.run_config.providers import (
    resolve_agent_provider_rules,
    validate_provider_name,
)
from nika.run_config.schema import RunConfig, default_run_config

logger = logging.getLogger(__name__)

ENV_RUN_CONFIG = _paths.ENV_RUN_CONFIG
DEFAULT_RUN_CONFIG_REL = _paths.DEFAULT_RUN_CONFIG_REL
REPO_ROOT = _paths.REPO_ROOT
default_run_config_path = _paths.default_run_config_path
resolve_run_config_path = _paths.resolve_run_config_path

_current: ContextVar[RunConfig | None] = ContextVar("nika_run_config", default=None)
_warned_missing = False


def export_run_config_env(path: str | Path | None = None) -> Path:
    """Export ``NIKA_RUN_CONFIG`` so spawn children reload the same YAML file."""
    cfg_path = resolve_run_config_path(path)
    os.environ[ENV_RUN_CONFIG] = str(cfg_path)
    return cfg_path


def load_run_config(path: str | Path | None = None) -> RunConfig:
    """Load YAML run config; only an implicit missing ``config/nika.yaml`` uses defaults."""
    global _warned_missing
    explicit = path is not None and bool(str(path).strip())
    cfg_path = resolve_run_config_path(path)

    if not cfg_path.is_file():
        if explicit or not _paths.is_default_run_config(cfg_path):
            raise _paths.RunConfigNotFoundError(f"Run config not found: {cfg_path}")
        if not _warned_missing:
            _warned_missing = True
            logger.warning(
                "Run config not found at %s; using built-in defaults. "
                "Copy config/nika.example.yaml to config/nika.yaml.",
                cfg_path,
            )
        return default_run_config()

    return RunConfig.model_validate(read_run_config_yaml(cfg_path))


def get_run_config() -> RunConfig:
    """Return the active run config for this context (loads default if unset)."""
    current = _current.get()
    if current is not None:
        return current
    cfg = load_run_config()
    _current.set(cfg)
    return cfg


# Honor ContextVar overrides and full schema validation for configured callers.
_paths._result_dir_provider = lambda: get_run_config().nika.result_dir


@contextmanager
def use_run_config(config: RunConfig) -> Iterator[None]:
    """Bind a Python caller's run settings for the duration of a benchmark."""
    token = _current.set(config)
    try:
        yield
    finally:
        _current.reset(token)


def set_run_config(config: RunConfig) -> None:
    _current.set(config)


def reset_run_config() -> None:
    _current.set(None)


def merge_cli(
    config: RunConfig,
    *,
    agent_type: str | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    reasoning_effort: str | None = None,
    access_role: str | None = None,
    base_url: str | None = None,
    result_dir: str | None = None,
    judge_provider: str | None = None,
    judge_model: str | None = None,
    sandbox_backend: str | None = None,
    sandbox_keep: bool | None = None,
    sandbox_cpus: int | None = None,
    sandbox_memory: str | None = None,
    sandbox_offline_sdk_wheels: bool | None = None,
    sandbox_upstream_proxy: str | None = None,
    batch_size: int | None = None,
    heavy_batch_size: int | None = None,
    case_timeout_sec: int | None = None,
    continue_on_error: bool | None = None,
    retry_passes: int | None = None,
    resume: bool | None = None,
    session_tag: str | None = None,
    release: str | None = None,
    split: str | None = None,
    enable_skills: bool | None = None,
    provider_lookup: Callable[[str], frozenset[str] | None] | None = None,
) -> RunConfig:
    """Apply non-None CLI overrides onto *config* (CLI wins)."""
    merged: dict[str, Any] = {}

    def override(*section: str, **values: Any) -> None:
        updates = {k: v for k, v in values.items() if v is not None}
        if not updates:
            return
        # The first override creates a fresh tree. Leave the caller's config intact.
        if not merged:
            merged.update(config.model_dump(mode="python"))
        target = merged
        for key in section:
            target = target[key]
        target.update(updates)

    override(
        "agent",
        type=agent_type,
        provider=llm_provider,
        model=model,
        max_steps=max_steps,
        reasoning_effort=reasoning_effort,
        base_url=base_url,
        enable_skills=enable_skills,
    )
    override("agent", "access", role=access_role)
    override("nika", result_dir=result_dir)
    override("nika", "judge", provider=judge_provider, model=judge_model)
    override(
        "nika",
        "sandbox",
        backend=sandbox_backend,
        keep=sandbox_keep,
        cpus=sandbox_cpus,
        memory=sandbox_memory,
        offline_sdk_wheels=sandbox_offline_sdk_wheels,
        upstream_proxy=sandbox_upstream_proxy,
    )
    override(
        "benchmark",
        batch_size=batch_size,
        heavy_batch_size=heavy_batch_size,
        case_timeout_sec=case_timeout_sec,
        continue_on_error=continue_on_error,
        retry_passes=retry_passes,
        resume=resume,
        session_tag=session_tag,
        release=release,
        split=split,
    )
    name = (agent_type or config.agent.type).strip()
    allowed, requires = resolve_agent_provider_rules(name)
    if requires and allowed is None and provider_lookup is not None:
        allowed = provider_lookup(name)
    if allowed is not None:
        provider = llm_provider if llm_provider is not None else config.agent.provider
        if (
            allowed
            and llm_provider is None
            and name.lower() != config.agent.type.strip().lower()
            and provider.strip().lower() not in allowed
        ):
            override("agent", provider=min(allowed))
        else:
            validate_provider_name(name, provider, allowed=allowed)
    return RunConfig.model_validate(merged) if merged else config


def dump_run_config(config: RunConfig, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(
        config.model_dump(mode="python"),
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(text, encoding="utf-8")


_effective_config_dir: Path | None = None


def persist_effective_run_config(config: RunConfig) -> Path:
    """Write the effective run config and export ``NIKA_RUN_CONFIG``.

    Benchmark trial workers spawn a new process and reload YAML from
    ``NIKA_RUN_CONFIG`` (they do not inherit the parent ContextVar). Persist the
    post-``merge_cli`` config so CLI overlays such as ``--base-url`` survive.
    """
    global _effective_config_dir
    if _effective_config_dir is None or not _effective_config_dir.is_dir():
        # One directory per process under runtime_dir(), removed at exit.
        parent = runtime_dir() / "run_configs"
        parent.mkdir(parents=True, exist_ok=True)
        _effective_config_dir = Path(tempfile.mkdtemp(prefix="run-config-", dir=parent))
        atexit.register(shutil.rmtree, _effective_config_dir, True)
    path = _effective_config_dir / "nika.yaml"
    dump_run_config(config, path)
    return export_run_config_env(path)
