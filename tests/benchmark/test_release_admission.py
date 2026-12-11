"""Contracts for the admission receipt and immutable split freezing."""

import pytest

from nika.workflows.benchmark import release
from nika.workflows.benchmark.admission_receipt import (
    AdmissionReceipt,
    CaseVerdict,
    case_id,
    required_stages,
    validate_receipt,
)


pytestmark = pytest.mark.contract
COMMIT = "a" * 40
IMAGES = {"nika/router:test": "sha256:" + "1" * 64}
A = {
    "scenario": "campus_lan",
    "problem": "mac_address_conflict",
    "inject": {"host_name": "h1"},
}
B = {**A, "problem": "host_ip_conflict"}


def receipt(*rows):
    return AdmissionReceipt(
        version=1,
        git_commit=COMMIT,
        git_dirty=False,
        images=IMAGES,
        cases={
            case_id(row): CaseVerdict(
                verdict="pass",
                stages=dict.fromkeys(
                    required_stages(row["problem"] == "healthy")
                    | {"config", "static_fault", "static_healthy", "deployed_effect"},
                    "pass",
                ),
                evidence_sha256="a" * 64,
            )
            for row in rows
        },
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing_case",
        "extra_case",
        "missing_stage",
        "failed",
        "no_evidence",
        "unexplained_exemption",
        "image",
        "commit",
        "dirty",
    ],
)
def test_freeze_contract_rejects_incomplete_evidence(change):
    record = receipt(A, B)
    state = (COMMIT, False)
    item = record.cases[case_id(A)]
    if change == "missing_case":
        del record.cases[case_id(B)]
    elif change == "extra_case":
        record.cases["f" * 64] = item
    elif change == "missing_stage":
        del item.stages["sham_oracle"]
    elif change == "failed":
        item.verdict = "fail"
    elif change == "no_evidence":
        item.stages["oracle"] = "no_evidence"
    elif change == "unexplained_exemption":
        item.stages["static_fault"] = "not_applicable"
    elif change == "image":
        record.images = {}
    elif change == "commit":
        state = ("b" * 40, False)
    else:
        state = (COMMIT, True)
    with pytest.raises(ValueError):
        validate_receipt(record, [A, B], state, IMAGES)


def test_freeze_requires_receipt_before_creating_destination(tmp_path, monkeypatch):
    for split in ("dev", "test"):
        (tmp_path / f"{split}.yaml").write_text("cases: []")
    monkeypatch.setattr(release, "load_benchmark_yaml", lambda *a, **k: [A])
    monkeypatch.setattr(release, "_validate_release_splits", lambda *a, **k: None)
    destination = tmp_path / "frozen"
    with pytest.raises(release.ReleaseError, match="admission.json"):
        release.freeze_split_release(
            version="candidate", source_dir=tmp_path, out_dir=destination
        )
    assert not destination.exists()


def test_split_healthy_ratio_uses_core_and_healthy_cases(monkeypatch):
    monkeypatch.setattr(release, "verify_dev_test_isolation", lambda **kwargs: None)
    monkeypatch.setattr(
        release,
        "_split_coverage",
        lambda rows: (
            release.REQUIRED_SPLIT_FAMILIES,
            release.REQUIRED_SPLIT_SCALES,
            release.REQUIRED_SPLIT_BACKENDS,
        ),
    )
    core = {**A, "slice": "core"}
    healthy = {**A, "problem": "healthy", "slice": "healthy"}
    twin = {**A, "slice": "vendor_twin"}
    dev = [core, healthy]
    release._validate_release_splits(
        dev, [core] * 9 + [healthy, twin], expected_failures={A["problem"]}
    )
    with pytest.raises(release.ReleaseError, match="healthy ratio"):
        release._validate_release_splits(
            dev, [core] * 10 + [healthy, twin], expected_failures={A["problem"]}
        )


def test_freeze_command_reads_an_external_admission_receipt(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from nika.cli.commands import benchmark as commands
    from nika.cli.main import app

    calls = {}

    def freeze(**kwargs):
        calls.update(kwargs)
        return type("Release", (), {"ref": "nika@9.9.9", "root": tmp_path})()

    monkeypatch.setattr(commands, "freeze_split_release", freeze)
    monkeypatch.setattr(commands, "preflight_release", lambda *a, **k: None)
    receipt = tmp_path / "outside" / "admission.json"

    result = CliRunner().invoke(
        app,
        [
            "benchmark",
            "freeze",
            "--version",
            "9.9.9",
            "--source",
            str(tmp_path),
            "--admission",
            str(receipt),
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls["admission_path"] == receipt


def test_freeze_tools_allowlist_covers_every_case_server():
    from nika.config import BENCHMARK_DIR
    from nika.mcp.registry import MCP_SERVER_SPECS
    from nika.workflows.benchmark.load_config import load_benchmark_yaml
    from nika.workflows.benchmark.release import _tools_for_cases, _verify_mcp_policy

    rows = load_benchmark_yaml(BENCHMARK_DIR / "working" / "cases.yaml")
    tools = _tools_for_cases(rows, version="9.9.9")

    allowed = tools["allowed_mcp_servers"]
    assert allowed == [name for name in MCP_SERVER_SPECS if name in allowed]
    assert "task_mcp_server" in allowed
    _verify_mcp_policy(rows, tools, version="9.9.9")
