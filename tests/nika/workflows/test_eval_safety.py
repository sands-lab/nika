"""Safety boundaries for evaluation and agent-only commands."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from nika import config
from nika.utils.session_store import SessionStore
from nika.workflows.eval import clean

pytestmark = pytest.mark.unit


def test_clean_protected_aliases(tmp_path, monkeypatch):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    alias = tmp_path / "link"
    for path in (
        Path("/"),
        Path.home(),
        config.REPO_ROOT,
        config.REPO_ROOT.parent,
        config.runtime_dir(),
        config.cache_dir(),
        config.state_dir(),
    ):
        alias.symlink_to(path)
        with pytest.raises(ValueError, match="Unsafe"):
            clean.clean_target(alias)
        alias.unlink()


def test_clean_invalid_config(monkeypatch):
    from nika.run_config import loader

    monkeypatch.setattr(
        loader, "get_run_config", Mock(side_effect=ValueError("bad config"))
    )
    with pytest.raises(ValueError, match="bad config"):
        clean.run_eval_clean(force=True)


def test_clean_confirmation_cannot_redirect(tmp_path, monkeypatch):
    root = tmp_path / "results"
    root.mkdir()
    target = clean.clean_target(root)
    root.rmdir()
    root.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="changed"):
        clean.run_eval_clean(
            confirmed_root=target,
            sessions_dir=tmp_path / "sessions",
            db_path=tmp_path / "index",
        )


def test_clean_reconciles_and_releases_before_deleting(tmp_path, monkeypatch):
    root = tmp_path / "results"
    sessions = tmp_path / "sessions"
    db = tmp_path / "index"
    store = SessionStore(sessions, db)
    args = dict(results_dir=root, sessions_dir=sessions, db_path=db)
    for sid in ("old", "orphan", "indexed"):
        path = root / sid
        path.mkdir(parents=True)
        meta = {"session_id": sid, "session_dir": str(path), "status": "finished"}
        (path / "run.json").write_text(json.dumps(meta))
        if sid != "old":
            meta["status"] = "running"
        store.create_session(meta)
    store.index.purge("orphan", session_dir=str(root / "orphan"))
    (sessions / "indexed.json").unlink()
    (root / "keep.txt").write_text("unrelated")
    with pytest.raises(ValueError, match="indexed.*orphan"):
        clean.run_eval_clean(**args)
    remove = clean.shutil.rmtree

    def replace_slot(staged):
        from nika.utils.locks import host_file_lock

        with host_file_lock(sessions / ".ownership.lock", blocking=False):
            assert not (root / "old").exists()
        (root / "old").mkdir()
        store.create_session({"session_id": "old", "session_dir": str(root / "old")})
        remove(staged)

    monkeypatch.setattr(clean.shutil, "rmtree", replace_slot)
    report = clean.run_eval_clean(**args, force=True)
    assert report.results_entries_removed == report.session_files_removed == 1
    assert store.is_running("old") and store.is_running("orphan")
    assert {r["session_id"] for r in store.list_running_sessions()} == {
        "old",
        "indexed",
    }
    assert {p.name for p in root.iterdir()} == {"old", "orphan", "indexed", "keep.txt"}


def test_summary_root_and_malformed_record(tmp_path, monkeypatch):
    from nika.run_config.loader import use_run_config
    from nika.run_config.schema import RunConfig
    from nika.workflows.eval.summary import collect_eval_summary

    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    root = tmp_path / "custom"
    bad = root / "bad" / "run.json"
    bad.parent.mkdir(parents=True)
    monkeypatch.chdir(bad.parent)
    with use_run_config(RunConfig.model_validate({"nika": {"result_dir": "custom"}})):
        outcome = collect_eval_summary()
        assert outcome.results_root == root
        assert outcome.csv_path == root / "0_summary/evaluation_summary.csv"
        bad.write_text("[]")
        with pytest.raises(ValueError, match=str(bad)):
            collect_eval_summary(session_ids=["other"])


def test_agent_only_imports(tmp_path):
    probe = """
import sys
sys.modules['docker'] = None
import nika.cli.commands.benchmark
import nika.cli.commands.session
import nika.execution.session_close
import nika.workflows.benchmark.run
import nika.workflows.benchmark.trial_execution
import nika.workflows.benchmark.engine_lifecycle
from unittest.mock import patch
from nika.utils.session_store import SessionStore
with (
    patch.object(SessionStore, 'get_session', return_value={'session_id': 'remote-trial', 'remote': True, 'status': 'running'}),
    patch('nika.remote.config.is_remote_enabled', return_value=True),
    patch('nika.execution.schedule.cancel_session_schedule', return_value=False),
    patch('nika.execution.session_close.cleanup_session_sandbox'),
    patch('nika.remote.workflows.remote_close_session') as remote_close,
):
    nika.cli.commands.session.session_close(session_id='remote-trial', yes=True)
    assert remote_close.call_args.kwargs['session_id'] == 'remote-trial'
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        check=True,
        timeout=30,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(sys.path),
            "NIKA_STATE_DIR": str(tmp_path),
        },
    )


def test_network_cleanup_bounded(monkeypatch):
    from nika.runtime.containerlab import runtime

    run = Mock(
        side_effect=[
            subprocess.CompletedProcess(
                [], 0, '[{"Labels":{"containerlab":"x"},"Containers":{}}]'
            ),
            subprocess.CompletedProcess([], 1, "", "Error: network br-demo not found"),
            subprocess.CompletedProcess([], 1, "", "daemon unavailable"),
            subprocess.TimeoutExpired("docker", 15),
        ]
    )
    monkeypatch.setattr(runtime.subprocess, "run", run)
    cleanup = runtime.remove_orphaned_containerlab_management_network
    cleanup("demo")
    with pytest.raises(RuntimeError, match="daemon unavailable"):
        cleanup("demo")
    with pytest.raises(RuntimeError, match="timed out"):
        cleanup("demo")
    assert all(0 < c.kwargs["timeout"] <= 60 for c in run.call_args_list)
