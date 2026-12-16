"""Run settings and ownership of shared resources."""

import hashlib
import io
import json
import sqlite3
import tarfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("document", ["false", "0", "[]", '""'])
def test_yaml_non_mapping(tmp_path, document):
    from nika.run_config.loader import load_run_config

    path = tmp_path / "config.yaml"
    path.write_text(document)
    with pytest.raises(ValueError, match="mapping"):
        load_run_config(path)
    path.write_text("")
    assert load_run_config(path).nika.result_dir == "results"


def test_explicit_provider_typo():
    from nika.run_config.loader import merge_cli
    from nika.run_config.schema import RunConfig

    cfg = RunConfig()
    for agent in (None, cfg.agent.type, "cli.claude"):
        with pytest.raises(ValueError, match="opneai"):
            merge_cli(cfg, agent_type=agent, llm_provider="opneai")
    assert merge_cli(cfg, agent_type="cli.claude").agent.provider == "anthropic"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_durations(value):
    from nika.run_config.schema import AgentLlmSettings, LabSettings, McpSettings

    for settings, key in [
        (LabSettings, "ready_max_wait_sec"),
        (McpSettings, "read_timeout_sec"),
        (AgentLlmSettings, "timeout_sec"),
    ]:
        with pytest.raises(ValueError):
            settings.model_validate({key: value})


def test_retry_stops_at_deadline(monkeypatch):
    from nika.net_env import verify

    sleeps = []
    clock = SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append)
    monkeypatch.setattr(verify, "time", clock)
    env = SimpleNamespace(
        name="lab",
        verify_lab=lambda: {"verified": False, "checks": {"ready": False}},
        VERIFY_MAX_WAIT_SEC=3,
        VERIFY_RETRY_DELAY_SEC=2,
    )
    with pytest.raises(verify.LabVerifyTimeoutError):
        verify.verify_lab_with_retry(env, full=True)
    assert sleeps == [2, 1]


def test_nft_recovery_concurrent_and_reused_handle():
    from nika.failures.support.nft_recovery import NftDropRecovery

    rules = {}

    def execute(node, command):
        if "delete rule" in command:
            del rules[int(command.split()[-1])]
            return ""
        if "list chain" in command:
            return "\n".join(f"{rule} # handle {h}" for h, rule in rules.items())
        return json.dumps(
            {
                "nftables": [
                    {
                        "rule": {
                            "chain": "input",
                            "table": "filter",
                            "family": "inet",
                            "handle": h,
                            "expr": [rule],
                        }
                    }
                    for h, rule in rules.items()
                ]
            }
        )

    runtime = SimpleNamespace(
        exec=execute,
        add_nft_drop_rule=lambda node, rule, **kw: rules.update(
            {101: rule, 202: "accept"}
        ),
    )
    recovery = NftDropRecovery()
    recovery.add(runtime, "node", "drop")
    assert recovery.restore(runtime)
    assert rules == {202: "accept"}
    recovery = NftDropRecovery()
    recovery.add(runtime, "node", "drop")
    rules[101] = "accept"
    assert not recovery.restore(runtime)
    assert rules == {101: "accept", 202: "accept"}


def test_helm_concurrent_install(tmp_path, monkeypatch):
    from nika.net_env.llmd_lab import lab

    data = io.BytesIO()
    arch = lab._HELM_ARCHITECTURE
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo(f"linux-{arch}/helm")
        entry.size = 4
        archive.addfile(entry, io.BytesIO(b"helm"))
    payload = data.getvalue()
    monkeypatch.setattr(lab, "cache_dir", lambda: tmp_path)
    monkeypatch.setitem(
        lab._HELM_ARCHIVE_SHA256, arch, hashlib.sha256(payload).hexdigest()
    )
    download = Mock(side_effect=lambda *a, **kw: io.BytesIO(payload))
    monkeypatch.setattr(lab.urllib.request, "urlopen", download)
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: lab._ensure_helm_binary(), range(4)))
    download.assert_called_once()
    assert len(set(paths)) == 1
    assert paths[0].read_bytes() == b"helm"
    assert paths[0].stat().st_mode & 0o777 == 0o755


def test_session_index_closes_connections(tmp_path, monkeypatch):
    from nika.utils.session_index import SessionIndex

    connections = []
    connect = sqlite3.connect

    def track(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track)
    index = SessionIndex(tmp_path / "sessions.db")
    index.upsert({"session_id": "one"})
    assert index.get_row("one")
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_nested_collectors():
    from nika.runtime.shared.execution import collect_exec_failures, note_exec_failure

    with collect_exec_failures() as outer:
        with collect_exec_failures() as inner:
            note_exec_failure("node", "first", "error")
        note_exec_failure("node", "second", "error")
    assert [e["cmd"] for e in outer] == ["first", "second"]
    assert [e["cmd"] for e in inner] == ["first"]
