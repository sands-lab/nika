"""Retry, status issue, and main gate decisions of .github/scripts/dev_nightly.py."""

from __future__ import annotations

import importlib.util
import io
import re
import sys
import zipfile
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


def _job(name: str, conclusion: str, *, junit: bool = True) -> dict:
    steps = [{"name": "Upload JUnit reports", "conclusion": "success"}] if junit else []
    return {
        "id": hash(name),
        "name": name,
        "conclusion": conclusion,
        "html_url": f"https://example.test/{name}",
        "steps": steps,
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
        # JUnit failures per (run id, attempt) and annotations per job id.
        self.reports: dict[tuple[int, int], dict[str, list[str]]] = {}
        self.notes: dict[int, list[str]] = {}
        self.attempt_jobs: dict[tuple[int, int], list[dict]] = {}

    def runs(self, workflow: str) -> list[dict]:
        return self.history[workflow]

    def runs_for_sha(self, workflow: str, sha: str) -> list[dict]:
        return [r for r in self.history[workflow] if r["head_sha"] == sha]

    def jobs(self, run: dict, attempt: int | None = None) -> list[dict]:
        if attempt is not None and (run["id"], attempt) in self.attempt_jobs:
            return self.attempt_jobs[(run["id"], attempt)]
        return self.job_lists.get(run["id"], [])

    def junit(self, run: dict, attempt: int) -> dict[str, list[str]]:
        return self.reports.get((run["id"], attempt), {})

    def annotations(self, job: dict) -> list[str]:
        return self.notes.get(job["id"], [])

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


def _junit_zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, text in files.items():
            bundle.writestr(name, text)
    return buffer.getvalue()


def test_junit_failures_lists_failed_and_errored_tests() -> None:
    report = """<testsuites><testsuite>
    <testcase classname="tests.a.TestX" name="test_ok"/>
    <testcase classname="tests.a.TestX" name="test_fail"><failure message="boom"/></testcase>
    <testcase classname="tests.a.TestX" name="test_skip"><skipped/></testcase>
    <testcase classname="" name="test_error"><error message="setup"/></testcase>
    </testsuite></testsuites>"""
    archive = _junit_zip({"a.xml": report, "notes.txt": "x", "b.xml": "<broken"})
    failing = dn.junit_failures(archive)
    assert failing[:2] == ["tests.a.TestX::test_fail", "test_error"]
    assert failing[2].startswith("b.xml: unreadable JUnit XML")


@pytest.mark.parametrize(
    ("reports", "annotations", "kind", "junit"),
    [
        (
            {"e2e k8s (ubuntu-24.04)": ["t::a"]},
            ["lost communication with the server"],
            "test",
            True,
        ),
        (
            {},
            ["The self-hosted runner: x lost communication with the server."],
            "infrastructure",
            True,
        ),
        (
            {},
            ["Error: toomanyrequests: You have reached your pull rate limit."],
            "infrastructure",
            True,
        ),
        ({}, ["Process completed with exit code 1."], "infrastructure", True),
        ({}, ["Process completed with exit code 1."], "test", False),
        (
            {"e2e k8s (ubuntu-24.04)": []},
            ["Process completed with exit code 1."],
            "test",
            True,
        ),
    ],
    ids=[
        "junit-failure-wins",
        "lost-runner",
        "registry",
        "no-junit",
        "no-junit-step",
        "check-after-tests",
    ],
)
def test_classify_job_separates_test_from_infrastructure_failures(
    reports: dict[str, list[str]], annotations: list[str], kind: str, junit: bool
) -> None:
    job = _job("e2e k8s (ubuntu-24.04)", "failure", junit=junit)
    assert dn.classify_job(job, reports, annotations).kind == kind


def test_reusable_workflow_jobs_match_their_junit_report() -> None:
    job = _job("every failure on the current engine / benchmark shard 3", "failure")
    cause = dn.classify_job(job, {"benchmark shard 3": ["t::x"]}, [])
    assert cause == dn.Cause("test", "`t::x`")
    assert dn.classify_job(job, {"benchmark shard 13": ["t::y"]}, []).kind == (
        "infrastructure"
    )


def test_test_failure_on_first_attempt_is_reported_without_a_rerun() -> None:
    api = FakeGitHub()
    api.history["Nightly"] = [_run(2, "failure")]
    job = _job("failure artifact e2e baseline-k8s (ubuntu-24.04)", "failure")
    api.job_lists[2] = [job]
    api.reports[(2, 1)] = {job["name"]: ["tests.x::test_link_flap"]}

    summary = dn.reconcile(api)

    assert ("rerun", 2) not in api.writes
    assert api.writes == [("create",)]
    assert "Nightly failed" in summary
    assert "test failure: `tests.x::test_link_flap`" in api.issue["body"]


def test_pass_after_an_infrastructure_retry_closes_nothing_and_names_the_cause() -> (
    None
):
    api = FakeGitHub()
    api.history["Nightly"] = [_run(2, "success", attempt=2)]
    job = _job("isp", "failure")
    api.attempt_jobs[(2, 1)] = [job]
    api.notes[job["id"]] = ["The runner has received a shutdown signal."]

    summary = dn.reconcile(api)

    assert "Nightly passed" in summary
    assert api.writes == []


def test_pass_after_test_failures_is_reported_as_flaky() -> None:
    api = FakeGitHub()
    api.history["Nightly"] = [_run(2, "success", attempt=2)]
    job = _job("isp", "failure")
    api.attempt_jobs[(2, 1)] = [job]
    api.reports[(2, 1)] = {"isp": ["tests.isp::test_fib"]}

    summary = dn.reconcile(api)

    assert "Nightly is flaky" in summary
    assert api.writes == [("create",)]
    assert "Flaky" in api.issue["body"] and "tests.isp::test_fib" in api.issue["body"]


def test_deflake_dispatches_give_no_nightly_verdict() -> None:
    api = FakeGitHub()
    sha = "f" * 40
    deflake = {
        **_run(3, "success", sha=sha),
        "display_title": "Nightly · dev · deflake",
    }
    api.history["Nightly"] = [deflake]
    assert dn.gate(api, 7, sha, "dev", True)[0] is False
    assert dn.finished(api, "Nightly", retry=True) == (None, None)


def _junit_uploads(workflow: dict) -> dict[str, list[dict]]:
    return {
        job_id: [
            step
            for step in job.get("steps", [])
            if "upload-artifact" in str(step.get("uses"))
            and str((step.get("with") or {}).get("name", "")).startswith("junit-a")
        ]
        for job_id, job in workflow["jobs"].items()
    }


@pytest.mark.parametrize("workflow_file", ["nightly.yml", "release-engine-verify.yml"])
def test_lab_jobs_upload_junit_under_their_job_name(workflow_file: str) -> None:
    import yaml

    root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows" / workflow_file).read_text())
    uploads = _junit_uploads(workflow)
    for job_id, job in workflow["jobs"].items():
        runs = "\n".join(str(s.get("run", "")) for s in job.get("steps", []))
        tests = len(
            re.findall(
                r"pytest --require-docker|-m tests\.benchmark\.test_engine", runs
            )
        )
        if not tests:
            continue
        assert runs.count("--junitxml") == tests, job_id
        (upload,) = uploads[job_id]
        assert upload["name"].startswith(dn.JUNIT_STEP), job_id
        assert upload["if"] == "always()", job_id
        assert re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", upload["uses"])
        label = upload["with"]["name"].removeprefix("junit-a${{ github.run_attempt }} ")
        assert label == job["name"], job_id


def test_nightly_deflake_mode_runs_only_the_deflake_job() -> None:
    import yaml

    root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/nightly.yml").read_text())
    inputs = (workflow.get("on") or workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["deflake_select"]["default"] == ""
    assert inputs["deflake_repeat"]["default"] == "0"
    assert workflow["run-name"].endswith("' · deflake' || '' }}")
    assert dn.DEFLAKE_SUFFIX == " · deflake"
    for job_id, job in workflow["jobs"].items():
        if job_id in {"dispatch-dev", "plan"}:
            continue
        expected = "==" if job_id == "deflake" else "!="
        assert job["if"] == f"needs.plan.outputs.deflake {expected} 'true'", job_id
