"""Host paths, environment bootstrap, and state-directory resolution."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from nika.utils.errors import NikaConfigError

# config.py lives at <repo>/src/nika/config.py
_PKG_DIR = Path(__file__).resolve().parent
REPO_ROOT = _PKG_DIR.parent.parent

# Set by the frontend for a benchmark engine container, which shares its state.
ENV_STATE_DIR = "NIKA_STATE_DIR"

ENV_RUN_CONFIG = "NIKA_RUN_CONFIG"
DEFAULT_RUN_CONFIG_REL = Path("config") / "nika.yaml"

# CLI default for commands that read or write a result directory.
ENV_RESULT_DIR = "NIKA_RESULT_DIR"

# Containerlab working directories. Containerlab exposes the topology and lab
# paths to every node (CLAB_LABEL_* variables), so they live outside the
# checkout, on local disk, under a name that does not identify NIKA. The path is
# fixed (not $TMPDIR), so every process of the user finds the same labs.
CLAB_RUNTIME_DIR = Path("/tmp") / f"labs-{os.getuid()}"

RESULTS_DIR = REPO_ROOT / "results"
BENCHMARK_DIR = REPO_ROOT / "benchmark"
BENCHMARK_POOL_DIR = BENCHMARK_DIR / "working" / "pool"
# Current nika-bench release. Locally built nika/* images are tagged with it.
BENCHMARK_VERSION = "0.2.0"

_bootstrapped = False


def bootstrap_environment() -> None:
    """Load ``.env`` from the repo root and prepend the venv bin dir to ``PATH``.

    Idempotent; called by CLI, server, and Python benchmark entrypoints rather
    than at module import time.
    """
    global _bootstrapped
    if _bootstrapped:
        return
    _bootstrapped = True

    from dotenv import load_dotenv

    # MCP servers may spawn with an unrelated cwd; load .env from repo root.
    load_dotenv(REPO_ROOT / ".env")

    # install.sh puts clab and gnmic next to this interpreter. Find them there,
    # ahead of older host copies, even when the venv is not activated.
    env_bin = Path(sys.prefix) / "bin"
    if sys.prefix != sys.base_prefix and str(env_bin) not in os.environ.get(
        "PATH", ""
    ).split(os.pathsep):
        os.environ["PATH"] = os.pathsep.join([str(env_bin), os.environ.get("PATH", "")])


@lru_cache
def _git_state_dir(repo_root: Path) -> Path:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return repo_root
    raw = completed.stdout.strip()
    if completed.returncode != 0 or not raw:
        return repo_root
    common = Path(raw)
    if not common.is_absolute():
        common = repo_root / common
    return common.resolve().parent


def state_dir() -> Path:
    """Return the root of all NIKA state (``runtime/`` and ``.nika_cache/``).

    ``NIKA_STATE_DIR`` sets it explicitly. Git checkouts share the main working
    tree: the parent of ``git rev-parse --git-common-dir``. Otherwise this is
    the repository root of the installed package.

    Call this and the functions below when a path is used. A module constant
    would keep the path from before ``bootstrap_environment`` loaded ``.env``.
    """
    override = os.environ.get(ENV_STATE_DIR, "").strip()
    if not override:
        return _git_state_dir(REPO_ROOT)
    path = Path(override).expanduser()
    if not path.is_absolute():
        raise ValueError("NIKA_STATE_DIR must be an absolute path")
    return path.resolve()


def runtime_dir() -> Path:
    return state_dir() / "runtime"


def cache_dir() -> Path:
    return state_dir() / ".nika_cache"


def sessions_dir() -> Path:
    return runtime_dir() / "sessions"


def sessions_db() -> Path:
    return runtime_dir() / "sessions.db"


def benchmark_runs_dir() -> Path:
    return runtime_dir() / "benchmark_runs"


def clab_runtime_root(*, create: bool = False) -> Path | None:
    """:data:`CLAB_RUNTIME_DIR` if it is a private directory of this user.

    Another local user could pre-create the predictable path, or make it a
    symlink; NIKA neither writes there nor deletes through it. With *create*,
    make it (mode 0700) when missing and raise when it is not ours; otherwise
    return ``None`` for a missing or foreign path.
    """
    return owned_runtime_dir(CLAB_RUNTIME_DIR, create=create)


def owned_runtime_dir(root: Path, *, create: bool) -> Path | None:
    """Validate the owner and file type before using a predictable host path."""
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
        return root
    if create:
        raise RuntimeError(f"{root} is not a directory owned by this user.")
    return None


def clab_workdir(lab_name: str) -> Path:
    """Create and return the Containerlab working directory of *lab_name*."""
    root = clab_runtime_root(create=True)
    assert root is not None
    workdir = root / lab_name
    workdir.mkdir(exist_ok=True)
    return workdir


def _absolutize_run_config_path(cfg_path: Path) -> Path:
    cfg_path = cfg_path.expanduser()
    if not cfg_path.is_absolute():
        return (REPO_ROOT / cfg_path).resolve()
    return cfg_path.resolve()


def default_run_config_path() -> Path:
    raw = os.environ.get(ENV_RUN_CONFIG, "").strip()
    if raw:
        return _absolutize_run_config_path(Path(raw))
    return (REPO_ROOT / DEFAULT_RUN_CONFIG_REL).resolve()


class RunConfigNotFoundError(NikaConfigError, FileNotFoundError):
    """The run config that the caller selected does not exist."""


def is_default_run_config(cfg_path: Path) -> bool:
    """Whether ``cfg_path`` is the optional ``config/nika.yaml`` of the checkout."""
    return cfg_path == (REPO_ROOT / DEFAULT_RUN_CONFIG_REL).resolve()


def resolve_run_config_path(path: str | Path | None = None) -> Path:
    """Resolve a run-config path to an absolute path (REPO_ROOT-relative allowed)."""
    if path is not None and not str(path).strip():
        path = None
    if path is None:
        return default_run_config_path()
    return _absolutize_run_config_path(Path(path))


def read_run_config_yaml(cfg_path: Path) -> dict[str, Any]:
    """Read a run configuration without loading the agent and provider schemas."""
    import yaml

    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {cfg_path}: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"Run config must be a mapping: {cfg_path}")
    return data


def _yaml_result_dir() -> str:
    path = default_run_config_path()
    data = read_run_config_yaml(path) if path.is_file() else {}
    settings = data.get("nika", {})
    if not isinstance(settings, dict):
        raise ValueError("nika must be a mapping")
    value = settings.get("result_dir", "results")
    if not isinstance(value, str):
        raise ValueError("nika.result_dir must be a non-empty path")
    return value


# The full loader supplies context-local settings once a caller imports it.
_result_dir_provider: Callable[[], str] = _yaml_result_dir


def resolve_results_root(
    result_dir: str | Path | None = None, *, strict: bool = True
) -> Path:
    """Return the directory under which session folders are created.

    Precedence: explicit *result_dir* (CLI) → ``nika.result_dir`` in run config →
    ``results/`` at the repository root. Relative paths resolve from the repo root.
    With strict=False, invalid configuration falls back to results/.
    """
    raw = str(result_dir).strip() if result_dir is not None else ""
    if not raw:
        try:
            raw = _result_dir_provider().strip()
            if not raw:
                raise ValueError("nika.result_dir must be a non-empty path")
        except ValueError:
            if strict:
                raise
            raw = "results"
    path = Path(raw)
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve()


def pkg_path(*parts: str) -> Path:
    """Return a path under the nika package root."""
    return _PKG_DIR.joinpath(*parts)
