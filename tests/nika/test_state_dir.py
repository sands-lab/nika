"""State root resolution and Docker bind-mount preflight."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nika import config
from nika.net_env.utils import k8s_workload_cache as cache

pytestmark = pytest.mark.unit

_GIT_IDENT = {
    "GIT_AUTHOR_NAME": "nika",
    "GIT_AUTHOR_EMAIL": "nika@test",
    "GIT_COMMITTER_NAME": "nika",
    "GIT_COMMITTER_EMAIL": "nika@test",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, **_GIT_IDENT},
    )


def test_worktree_shares_main_checkout(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(config.ENV_STATE_DIR, raising=False)
    main = tmp_path / "main"
    worktree = tmp_path / "worktree"
    main.mkdir()
    _git(main, "init")
    _git(main, "commit", "--allow-empty", "-m", "init")
    _git(main, "worktree", "add", str(worktree), "HEAD")
    for checkout in (main, worktree):
        monkeypatch.setattr(config, "REPO_ROOT", checkout)
        assert config.state_dir() == main.resolve()


def test_fallback_when_not_a_git_checkout(monkeypatch) -> None:
    monkeypatch.delenv(config.ENV_STATE_DIR, raising=False)

    def _no_git(*_args, **_kwargs):
        raise OSError("no git")

    monkeypatch.setattr(config.subprocess, "run", _no_git)
    config._git_state_dir.cache_clear()
    assert config.state_dir() == config.REPO_ROOT
    config._git_state_dir.cache_clear()


def test_nfs_bind_path_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cache.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="nfs\n")
    )
    with pytest.raises(RuntimeError, match="NFS"):
        cache.ensure_docker_bind_path(tmp_path / "missing" / "x")


def test_sandbox_package_caches_follow_state_dir():
    from nika.agents.sandbox import npm, wheels

    assert npm._npm_cache() == config.cache_dir() / "agent-npm"
    assert wheels._wheel_cache() == config.cache_dir() / "agent-wheels"


def test_local_bind_path_accepted(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cache.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="ext2/ext3\n")
    )
    cache.ensure_docker_bind_path(tmp_path)


def test_python_api_run_bootstraps_before_importing_workflow(tmp_path: Path) -> None:
    import sys

    bootstrapped_root = tmp_path / "bootstrapped-state"
    probe = f"""
import os
import sys
import nika
import nika.benchmark as benchmark_mod

events = []

def fake_bootstrap():
    assert "nika.workflows.benchmark.run" not in sys.modules, (
        "workflow imported before bootstrap_environment()"
    )
    os.environ["NIKA_STATE_DIR"] = {str(bootstrapped_root)!r}
    events.append("bootstrapped")

benchmark_mod.bootstrap_environment = fake_bootstrap
try:
    nika.run([object()])
except TypeError:
    pass
else:
    raise AssertionError("Expected TypeError for invalid task object")

assert events == ["bootstrapped"]
from nika.utils.session_store import SessionStore
store = SessionStore()
expected_runtime = {str(bootstrapped_root.resolve() / "runtime")!r}
assert str(store.sessions_dir) == expected_runtime + "/sessions"
assert str(store.index.db_path) == expected_runtime + "/sessions.db"
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Python API bootstrap probe failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def test_python_api_requires_explicit_valid_selection(monkeypatch, tmp_path):
    import nika
    from nika.run_config.loader import get_run_config
    from nika.workflows.benchmark import run as workflow

    task = nika.Task(scenario="dc_clos", topo_size="s", failure="healthy")
    config = nika.RunConfig.model_validate(
        {
            "agent": {"type": "mock", "model": "mock-v1"},
            "nika": {"result_dir": str(tmp_path)},
        }
    )
    launches = []
    original = get_run_config()

    def launch(**kwargs):
        assert get_run_config() is config
        launches.append(kwargs)

    monkeypatch.setattr(workflow, "run_benchmark_trials", launch)
    for invalid in (True, 0, 1.5):
        with pytest.raises(ValueError, match="n_trials"):
            nika.run(task, config=config, n_trials=invalid)
    with pytest.raises(ValueError, match="task_ids"):
        nika.run(task, config=config, task_ids=[])
    with pytest.raises(ValueError, match="Task"):
        nika.run([], config=config)
    assert not launches
    assert (
        nika.run(task, config=config, n_trials=2, task_ids=[task.task_id])
        == tmp_path.resolve()
    )
    [options] = launches
    assert options["tasks"] == [task] and options["task_ids"] == [task.task_id]
    assert options["yes"] and options["n_trials"] == 2
    assert get_run_config() is original
