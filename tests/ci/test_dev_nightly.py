"""Retry, status issue, and main gate decisions of .github/scripts/dev_nightly.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "dev_nightly.py"
_SPEC = importlib.util.spec_from_file_location("dev_nightly", _PATH)
dn = importlib.util.module_from_spec(_SPEC)
sys.modules["dev_nightly"] = dn
_SPEC.loader.exec_module(dn)


def _run(
    run_id: int, conclusion: str, *, attempt: int = 1, sha: str = "a" * 40
) -> dict:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "status": "completed",
        "conclusion": conclusion,
        "head_sha": sha,
        "head_branch": "dev",
        "event": "workflow_dispatch",
        "html_url": f"https://example.test/runs/{run_id}",
        "updated_at": "2026-12-14T00:00:00Z",
    }


def _job(name: str, conclusion: str) -> dict:
    return {
        "id": hash(name),
        "name": name,
        "conclusion": conclusion,
        "html_url": f"https://example.test/{name}",
    }


class FakeGitHub(dn.GitHub):
    """Run history and issue state in memory; records every write."""

    def __init__(self) -> None:
        super().__init__("owner/repo")
        self.history: dict[str, list[dict]] = {"Nightly": [], "CI": []}
        self.job_lists: dict[int, list[dict]] = {}
        self.issue: dict | None = None
        self.writes: list[tuple] = []
        self.files: list[str] = ["src/nika/cli.py"]

    def runs(self, workflow: str) -> list[dict]:
        return self.history[workflow]

    def runs_for_sha(self, workflow: str, sha: str) -> list[dict]:
        return [r for r in self.history[workflow] if r["head_sha"] == sha]

    def jobs(self, run: dict) -> list[dict]:
        return self.job_lists.get(run["id"], [])

    def rerun_failed(self, run: dict) -> bool:
        self.writes.append(("rerun", run["id"]))
        run["status"] = "queued"
        return True

    def status_issue(self) -> dict | None:
        return self.issue

    def create_issue(self, body: str) -> dict:
        self.issue = {"number": 1, "state": "open", "body": body}
        self.writes.append(("create",))
        return self.issue

    def edit_issue(self, number: int, **fields) -> None:
        self.issue.update(fields)
        self.writes.append(("edit", *sorted(fields)))

    def comment(self, number: int, body: str) -> None:
        self.writes.append(("comment", body))

    def open_prs_into_main(self) -> list[dict]:
        return []

    def pr_files(self, number: int) -> list[str]:
        return self.files


@pytest.mark.parametrize(
    ("conclusion", "jobs", "verdict"),
    [
        ("success", [], True),
        ("failure", [], False),
        ("startup_failure", [], False),
        (
            "cancelled",
            [_job("shard 7", "failure"), _job("shard 1", "cancelled")],
            False,
        ),
        ("cancelled", [_job("shard 1", "cancelled")], None),
        ("skipped", [], None),
    ],
)
def test_judge(conclusion: str, jobs: list[dict], verdict: bool | None) -> None:
    assert dn.judge(_run(1, conclusion), jobs) is verdict


def test_failed_first_attempt_is_retried_before_it_is_reported() -> None:
    api = FakeGitHub()
    api.history["Nightly"] = [_run(2, "failure")]
    api.job_lists[2] = [_job("isp", "failure")]

    dn.reconcile(api)

    assert api.writes == [("rerun", 2)]
    assert api.issue is None


def test_issue_lifecycle_tracks_new_and_still_failing_jobs() -> None:
    api = FakeGitHub()
    api.history["CI"] = [_run(10, "success")]
    api.history["Nightly"] = [_run(2, "failure", attempt=2), _run(1, "failure")]
    api.job_lists[1] = [_job("isp", "failure")]
    api.job_lists[2] = [_job("isp", "failure"), _job("clab", "failure")]

    summary = dn.reconcile(api)
    assert "Nightly failed" in summary and "https://example.test/runs/2" in summary
    assert "CI passed" in summary and "https://example.test/runs/10" in summary
    assert api.writes == [("create",)]
    assert (
        "| still failing |" in api.issue["body"]
        and "| new failure |" in api.issue["body"]
    )

    api.writes.clear()
    dn.reconcile(api)
    assert api.writes == []

    api.history["Nightly"].insert(0, _run(3, "success", sha="b" * 40))
    dn.reconcile(api)
    assert [w[0] for w in api.writes] == ["edit", "comment", "edit"]
    assert "Nightly passed" in api.writes[1][1]
    assert api.issue["state"] == "closed"

    api.writes.clear()
    api.history["Nightly"].insert(0, _run(4, "failure", attempt=2))
    api.job_lists[4] = [_job("isp", "failure")]
    dn.reconcile(api)
    assert api.writes == [("create",)]


def test_manually_closed_issue_stays_closed_until_a_new_failure() -> None:
    api = FakeGitHub()
    api.history["Nightly"] = [_run(2, "failure", attempt=2)]
    dn.reconcile(api)
    api.issue["state"] = "closed"
    api.writes.clear()

    dn.reconcile(api)

    assert api.writes == []


def test_gate_requires_the_latest_finished_nightly_on_the_head_commit_to_pass() -> None:
    api = FakeGitHub()
    sha = "c" * 40
    assert dn.gate(api, 7, sha, "dev", True)[0] is False

    api.history["Nightly"] = [_run(5, "success", sha=sha)]
    assert dn.gate(api, 7, sha, "dev", True)[0] is True

    api.history["Nightly"].insert(0, _run(6, "cancelled", sha=sha))
    assert dn.gate(api, 7, sha, "dev", True)[0] is True

    api.history["Nightly"].insert(0, _run(8, "failure", sha=sha))
    api.job_lists[8] = [_job("isp", "failure")]
    ok, message = dn.gate(api, 7, sha, "dev", True)
    assert ok is False and "isp" in message


def test_gate_exempts_pull_requests_that_change_only_github_files() -> None:
    api = FakeGitHub()
    api.files = [".github/workflows/nightly.yml", ".github/scripts/dev_nightly.py"]
    assert dn.gate(api, 7, "d" * 40, "fix", True)[0] is True
    api.files.append("src/nika/config.py")
    assert dn.gate(api, 7, "d" * 40, "fix", True)[0] is False


def test_passing_nightly_reruns_only_a_ci_ok_that_the_gate_failed() -> None:
    sha = "e" * 40
    reruns: list[int] = []

    class Api(FakeGitHub):
        def open_prs_into_main(self) -> list[dict]:
            return [{"number": 9, "head": {"sha": sha}}]

        def rerun_job(self, job: dict) -> None:
            reruns.append(job["id"])

    api = Api()
    ci = {**_run(20, "failure", sha=sha), "event": "pull_request"}
    api.history["CI"] = [ci]
    steps = {dn.JOBS_STEP: "success", dn.GATE_STEP: "failure"}
    api.job_lists[20] = [
        {
            "id": 1,
            "name": "ci-ok",
            "steps": [{"name": k, "conclusion": v} for k, v in steps.items()],
        }
    ]
    dn.rerun_gates(api, sha)
    assert reruns == [1]

    reruns.clear()
    api.job_lists[20][0]["steps"][0]["conclusion"] = "failure"
    dn.rerun_gates(api, sha)
    assert reruns == []
