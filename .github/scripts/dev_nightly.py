#!/usr/bin/env python3
"""Track the Nightly and CI runs on dev, and gate pull requests into main on Nightly.

``reconcile`` reruns the failed jobs of a first attempt once when every failure
is an infrastructure failure, then keeps a single GitHub issue in step with the
latest finished run of each workflow on dev. A job failed for infrastructure
reasons when its annotations name a lost runner, a runner queue timeout, or a
download, registry, or disk error, or when a job with a JUnit upload step
uploaded no report because it stopped before its tests finished. A job whose JUnit report contains a
failure or an error failed a test; such a run is reported at once and never
rerun, so a flaky test cannot pass on a retry unnoticed. It derives everything
from the run history, the JUnit artifacts, and the state stored in the issue,
so running it again, or from several triggers, gives the same result.

``gate`` passes a pull request into main only when the latest finished Nightly
on its head commit passed. Pull requests that change only ``.github/`` are exempt.

Both commands call the GitHub API through ``gh`` and need only the standard library.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from xml.etree import ElementTree

WORKFLOWS = {"Nightly": "nightly.yml", "CI": "ci.yml"}
BRANCH = "dev"
MARKER = "nika-dev-nightly-status"
TITLE = "Nightly or CI fails on dev"
LABELS = ["bug"]
RUN_FAILED = {"failure", "timed_out", "startup_failure"}
JOB_FAILED = {"failure", "timed_out"}
RETRIED = {"failure", "timed_out"}
# Step names in ci.yml's ci-ok job.
GATE_STEP = "Require a passing Nightly for pull requests into main"
JOBS_STEP = "Require every gated job to pass or be skipped"
FILES_LIMIT = 3000  # The pull request files API returns at most this many.
STATE_RE = re.compile(rf"<!-- {MARKER} (\{{.*?\}}) -->")
# Job annotations that mean the runner or the network failed, not the code.
INFRA_RE = re.compile(
    r"lost communication with the server"
    r"|exceeded the maximum execution time while awaiting a runner"
    r"|was not acquired by runner"
    r"|runner has received a shutdown signal"
    r"|download has timed out"
    r"|failed to fetch"
    r"|toomanyrequests"
    r"|rate limit"
    r"|503 service unavailable"
    r"|curl: \(22\).*\b50[0-9]\b"
    r"|no space left on device",
    re.I,
)
# Lab workflows upload JUnit as "junit-a<attempt> <job name>".
JUNIT_PREFIX = "junit-a"
# Lab workflows name that upload step "Upload JUnit report" or "Upload JUnit reports".
JUNIT_STEP = "Upload JUnit"
# Nightly's run name for a deflake dispatch, which repeats chosen tests only.
DEFLAKE_SUFFIX = " · deflake"
SHOWN_TESTS = 5


class GitHub:
    """The GitHub API calls the commands make, through ``gh api``."""

    def __init__(self, repo: str) -> None:
        self.repo = repo

    def _api(self, path: str, *, method: str = "GET", body: dict | None = None):
        args = ["gh", "api", "-X", method, path]
        if body is not None:
            args += ["--input", "-"]
        out = subprocess.run(
            args,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            raise RuntimeError(f"gh api {method} {path}: {out.stderr.strip()}")
        return json.loads(out.stdout) if out.stdout.strip() else None

    def _pages(self, path: str, key: str | None, *, pages: int = 10) -> list[dict]:
        items: list[dict] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, pages + 1):
            data = self._api(f"{path}{sep}per_page=100&page={page}")
            batch = data[key] if key else data
            items += batch
            if len(batch) < 100:
                break
        return items

    def runs(self, workflow: str) -> list[dict]:
        """Manual runs of a workflow on dev, newest first."""
        path = (
            f"repos/{self.repo}/actions/workflows/{WORKFLOWS[workflow]}/runs"
            f"?branch={BRANCH}&event=workflow_dispatch&per_page=30"
        )
        return self._api(path)["workflow_runs"]

    def runs_for_sha(self, workflow: str, sha: str) -> list[dict]:
        """Runs of a workflow on a commit from any branch, newest first."""
        path = f"repos/{self.repo}/actions/workflows/{WORKFLOWS[workflow]}/runs?head_sha={sha}"
        return self._pages(path, "workflow_runs", pages=2)

    def jobs(self, run: dict, attempt: int | None = None) -> list[dict]:
        """Jobs of one attempt, the latest by default; jobs carried over from earlier attempts included."""
        number = attempt or run["run_attempt"]
        path = f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{number}/jobs"
        return self._pages(path, "jobs")

    def annotations(self, job: dict) -> list[str]:
        """Messages of a job's annotations; empty when they cannot be read."""
        try:
            rows = self._api(
                f"repos/{self.repo}/check-runs/{job['id']}/annotations?per_page=50"
            )
        except RuntimeError as err:
            print(
                f"::warning::Could not read the annotations of job {job['id']}: {err}"
            )
            return []
        return [str(row.get("message") or "") for row in rows or []]

    def junit(self, run: dict, attempt: int) -> dict[str, list[str]]:
        """Failing test ids per job name, for every JUnit report the attempt uploaded."""
        prefix = f"{JUNIT_PREFIX}{attempt} "
        reports: dict[str, list[str]] = {}
        path = f"repos/{self.repo}/actions/runs/{run['id']}/artifacts"
        for artifact in self._pages(path, "artifacts", pages=3):
            name = artifact["name"]
            if not name.startswith(prefix) or artifact.get("expired"):
                continue
            label = name[len(prefix) :]
            try:
                data = self._raw(
                    f"repos/{self.repo}/actions/artifacts/{artifact['id']}/zip"
                )
            except RuntimeError as err:
                # An unreadable report must not turn a test failure into a retry.
                reports[label] = [f"unreadable JUnit artifact: {err}"]
                continue
            reports[label] = junit_failures(data)
        return reports

    def _raw(self, path: str) -> bytes:
        out = subprocess.run(["gh", "api", path], capture_output=True, check=False)
        if out.returncode != 0:
            raise RuntimeError(f"gh api {path}: {out.stderr.decode(errors='replace')}")
        return out.stdout

    def rerun_failed(self, run: dict) -> bool:
        try:
            self._api(
                f"repos/{self.repo}/actions/runs/{run['id']}/rerun-failed-jobs",
                method="POST",
            )
        except RuntimeError as err:
            print(
                f"::warning::Could not rerun the failed jobs of run {run['id']}: {err}"
            )
            return False
        return True

    def rerun_job(self, job: dict) -> None:
        self._api(f"repos/{self.repo}/actions/jobs/{job['id']}/rerun", method="POST")

    def status_issue(self) -> dict | None:
        """The newest issue this script opened, open or closed."""
        path = f"repos/{self.repo}/issues?state=all&creator=github-actions[bot]&sort=created&direction=desc"
        for issue in self._pages(path, None, pages=3):
            if "pull_request" not in issue and STATE_RE.search(issue.get("body") or ""):
                return issue
        return None

    def create_issue(self, body: str) -> dict:
        return self._api(
            f"repos/{self.repo}/issues",
            method="POST",
            body={"title": TITLE, "body": body, "labels": LABELS},
        )

    def edit_issue(self, number: int, **fields) -> None:
        self._api(f"repos/{self.repo}/issues/{number}", method="PATCH", body=fields)

    def comment(self, number: int, body: str) -> None:
        self._api(
            f"repos/{self.repo}/issues/{number}/comments",
            method="POST",
            body={"body": body},
        )

    def open_prs_into_main(self) -> list[dict]:
        return self._pages(
            f"repos/{self.repo}/pulls?state=open&base=main", None, pages=2
        )

    def pr_files(self, number: int) -> list[str]:
        files = self._pages(
            f"repos/{self.repo}/pulls/{number}/files", None, pages=FILES_LIMIT // 100
        )
        return [f["filename"] for f in files]


class DryRun(GitHub):
    """Reads from GitHub but prints writes instead of making them."""

    def __init__(self, repo: str) -> None:
        super().__init__(repo)
        self.issue: dict | None = None

    def rerun_failed(self, run: dict) -> bool:
        print(f"[dry-run] rerun the failed jobs of run {run['id']}")
        return True

    def rerun_job(self, job: dict) -> None:
        print(f"[dry-run] rerun job {job['id']} ({job['name']})")

    def status_issue(self) -> dict | None:
        return self.issue if self.issue is not None else super().status_issue()

    def create_issue(self, body: str) -> dict:
        print(f"[dry-run] create issue {TITLE!r} labelled {LABELS}:\n{body}\n")
        self.issue = {"number": 0, "state": "open", "body": body}
        return self.issue

    def edit_issue(self, number: int, **fields) -> None:
        shown = {k: v for k, v in fields.items() if k != "body"}
        print(
            f"[dry-run] edit issue #{number} {shown}"
            + (f":\n{fields['body']}\n" if "body" in fields else "")
        )
        self.issue = {
            **(self.issue or super().status_issue() or {}),
            "number": number,
            **fields,
        }

    def comment(self, number: int, body: str) -> None:
        print(f"[dry-run] comment on issue #{number}:\n{body}\n")


def junit_failures(archive: bytes) -> list[str]:
    """Test ids with a ``<failure>`` or ``<error>`` in the JUnit XML files of an artifact zip."""
    failing: list[str] = []
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        for member in sorted(bundle.namelist()):
            if not member.endswith(".xml"):
                continue
            try:
                root = ElementTree.fromstring(bundle.read(member))
            except ElementTree.ParseError as err:
                failing.append(f"{member}: unreadable JUnit XML ({err})")
                continue
            for case in root.iter("testcase"):
                if case.find("failure") is None and case.find("error") is None:
                    continue
                classname = case.get("classname") or ""
                name = case.get("name") or "?"
                failing.append(f"{classname}::{name}" if classname else name)
    return failing


@dataclass(frozen=True)
class Cause:
    """Why a job failed: ``infrastructure`` is rerun once, ``test`` never is."""

    kind: str
    detail: str


def _job_tests(job_name: str, reports: dict[str, list[str]]) -> list[str] | None:
    """Failing tests of a job, or None when the job uploaded no JUnit report.

    A reusable workflow prefixes its job names with the caller's job name.
    """
    hits = [
        tests
        for label, tests in reports.items()
        if job_name == label or job_name.endswith(f" / {label}")
    ]
    if not hits:
        return None
    return [test for tests in hits for test in tests]


def classify_job(
    job: dict, reports: dict[str, list[str]], annotations: list[str]
) -> Cause:
    """Classify a failed job from its JUnit report and its annotations."""
    tests = _job_tests(job["name"], reports)
    if tests:
        shown = ", ".join(f"`{t}`" for t in tests[:SHOWN_TESTS])
        more = len(tests) - SHOWN_TESTS
        return Cause("test", shown + (f" and {more} more" if more > 0 else ""))
    infra = next((m for m in annotations if INFRA_RE.search(m)), None)
    if infra is not None:
        return Cause("infrastructure", infra.strip().splitlines()[0][:200])
    if tests is None and any(
        str(step.get("name", "")).startswith(JUNIT_STEP)
        for step in job.get("steps") or []
    ):
        return Cause(
            "infrastructure", "no JUnit report; the job stopped before its tests ended"
        )
    if tests is None:
        return Cause("test", "the job failed and reports no JUnit tests")
    return Cause("test", "every test passed, but a check after the tests failed")


def classify_failures(
    api: GitHub, run: dict, jobs: list[dict], attempt: int
) -> dict[str, Cause]:
    """The cause of each failed job of one attempt, by job name."""
    failed = [j for j in jobs if j["conclusion"] in JOB_FAILED]
    if not failed:
        return {}
    reports = api.junit(run, attempt)
    return {j["name"]: classify_job(j, reports, api.annotations(j)) for j in failed}


@dataclass
class Result:
    """The verdict of one finished run.

    ``causes`` explains the failed jobs. ``retried`` holds the first-attempt
    failures of a run that passed on a later attempt; a test among them makes
    the run flaky, which counts as a failure.
    """

    workflow: str
    run: dict
    ok: bool
    failed: list[dict]
    cancelled: int
    causes: dict[str, Cause] = field(default_factory=dict)
    retried: dict[str, Cause] = field(default_factory=dict)

    @property
    def flaky(self) -> bool:
        return any(c.kind == "test" for c in self.retried.values())

    @property
    def key(self) -> dict:
        return {
            "run": self.run["id"],
            "attempt": self.run["run_attempt"],
            "ok": self.ok,
        }


def is_deflake(run: dict) -> bool:
    """A deflake dispatch skips the regular jobs, so it gives no Nightly verdict."""
    return str(run.get("display_title") or "").endswith(DEFLAKE_SUFFIX)


def judge(run: dict, jobs: list[dict]) -> bool | None:
    """True if the run passed, False if it failed, None if it has no verdict.

    A cancelled run counts as failed when one of its jobs failed before the
    cancellation; otherwise it has no verdict and is skipped.
    """
    conclusion = run["conclusion"]
    if conclusion == "success":
        return True
    if conclusion in RUN_FAILED:
        return False
    if conclusion == "cancelled" and any(j["conclusion"] in JOB_FAILED for j in jobs):
        return False
    return None


def evaluate(
    api: GitHub,
    workflow: str,
    run: dict,
    *,
    jobs: list[dict] | None = None,
    explain: bool = False,
) -> Result | None:
    """Judge a run; with ``explain``, also classify its failures and earlier attempts."""
    if jobs is None:
        jobs = [] if run["conclusion"] == "success" else api.jobs(run)
    ok = judge(run, jobs)
    if ok is None:
        return None
    failed = [j for j in jobs if j["conclusion"] in JOB_FAILED]
    cancelled = sum(j["conclusion"] == "cancelled" for j in jobs)
    result = Result(workflow, run, ok, failed, cancelled)
    if explain:
        result.causes = classify_failures(api, run, failed, run["run_attempt"])
        if ok and run["run_attempt"] > 1:
            first = api.jobs(run, attempt=1)
            result.retried = classify_failures(api, run, first, 1)
            result.ok = not result.flaky
    return result


def finished(
    api: GitHub, workflow: str, *, retry: bool
) -> tuple[Result | None, Result | None]:
    """The latest and the previous finished run of a workflow on dev.

    When the newest completed run is a first attempt whose jobs all failed for
    infrastructure reasons, its failed jobs are rerun once and it is left out
    until the rerun finishes. A test failure is reported without a rerun. If
    the rerun cannot start, the run counts as finished.
    """
    found: list[Result] = []
    newest = True
    for run in api.runs(workflow):
        if run["status"] != "completed" or is_deflake(run):
            continue
        jobs = None
        if (
            newest
            and retry
            and run["run_attempt"] == 1
            and run["conclusion"] in RETRIED
        ):
            newest = False
            jobs = api.jobs(run)
            causes = classify_failures(api, run, jobs, 1)
            tests = sorted(name for name, c in causes.items() if c.kind == "test")
            if tests:
                print(
                    f"::warning::{workflow}: not rerunning {run['html_url']}; "
                    f"tests failed in {', '.join(tests)}"
                )
            elif api.rerun_failed(run):
                print(f"{workflow}: reran the failed jobs of {run['html_url']}")
                continue
        newest = False
        result = evaluate(api, workflow, run, jobs=jobs, explain=True)
        if result is not None:
            found.append(result)
            if len(found) == 2:
                break
    found += [None, None]
    return found[0], found[1]


def _jobs(count: int, kind: str = "failed") -> str:
    return f"{count} {kind} job{'' if count == 1 else 's'}"


def _sha_link(repo: str, sha: str) -> str:
    return f"[`{sha[:9]}`](https://github.com/{repo}/commit/{sha})"


def _run_link(run: dict) -> str:
    attempt = f", attempt {run['run_attempt']}" if run["run_attempt"] > 1 else ""
    return f"[run {run['id']}{attempt}]({run['html_url']})"


def _cause(cause: Cause | None) -> str:
    if cause is None:
        return "-"
    kind = "infrastructure" if cause.kind == "infrastructure" else "test failure"
    return f"{kind}: {cause.detail}".replace("|", "\\|")


def section(
    repo: str, workflow: str, current: Result | None, previous: Result | None
) -> str:
    """The issue body section for one workflow."""
    lines = [f"## {workflow}", ""]
    if current is None:
        return "\n".join(lines + ["No finished run on `dev` yet.", ""])
    run = current.run
    if current.flaky:
        verdict = "Flaky: attempt 1 failed tests, and a rerun passed"
    elif current.ok and current.retried:
        verdict = "Passed after an infrastructure retry"
    else:
        verdict = "Passed" if current.ok else f"Failed ({run['conclusion']})"
    lines.append(
        f"{verdict} in {_run_link(run)} on `dev` at {_sha_link(repo, run['head_sha'])}, updated {run['updated_at']}."
    )
    if previous is None:
        lines.append("No earlier finished run to compare with.")
    else:
        if previous.ok:
            state = "passed"
        elif previous.flaky:
            state = "was flaky"
        else:
            state = f"failed with {_jobs(len(previous.failed))}"
        lines.append(
            f"The previous finished run, {_run_link(previous.run)} at "
            f"{_sha_link(repo, previous.run['head_sha'])}, {state}."
        )
    if current.retried:
        lines += ["", "| Job failed on attempt 1 | Cause |", "| --- | --- |"]
        lines += [
            f"| {name} | {_cause(cause)} |"
            for name, cause in sorted(current.retried.items())
        ]
    if current.ok or current.flaky:
        return "\n".join(lines + [""])
    before = {j["name"] for j in previous.failed} if previous else set()
    lines.append("")
    if current.failed:
        lines += [
            "| Job | Result | Cause | Compared with the previous run |",
            "| --- | --- | --- | --- |",
        ]
        for job in sorted(current.failed, key=lambda j: j["name"]):
            if previous is None:
                change = "no earlier run"
            elif job["name"] in before:
                change = "still failing"
            else:
                change = "new failure"
            cause = _cause(current.causes.get(job["name"]))
            lines.append(
                f"| [{job['name']}]({job['html_url']}) | {job['conclusion']} | {cause} | {change} |"
            )
    else:
        lines.append(f"No job failed; the run finished as `{run['conclusion']}`.")
    if current.cancelled:
        lines.append(f"\n{_jobs(current.cancelled, 'cancelled')} in addition.")
    fixed = sorted(before - {j["name"] for j in current.failed})
    if fixed:
        lines.append(
            f"\nFailed in the previous run and passed in this one: {', '.join(fixed)}."
        )
    return "\n".join(lines + [""])


def render(repo: str, results: dict[str, tuple[Result | None, Result | None]]) -> str:
    state = {w: cur.key for w, (cur, _) in results.items() if cur is not None}
    workflow_url = f"https://github.com/{repo}/actions/workflows/dev-nightly-status.yml"
    parts = [
        f"<!-- {MARKER} {json.dumps(state, sort_keys=True)} -->",
        "The scheduled Nightly on `main` starts Nightly and CI on `dev` each day. This issue shows "
        "the latest finished run of each. A first attempt that failed only for infrastructure "
        "reasons (a lost runner, a download or registry error, or no JUnit report) is retried once "
        "before it is reported. Test failures are reported without a retry, and a run that passed "
        f"only on a rerun after test failures counts as flaky. [Report dev CI failures]({workflow_url}) "
        "updates this issue after each run and closes it when both workflows pass.",
        "",
    ]
    parts += [section(repo, w, cur, prev) for w, (cur, prev) in results.items()]
    return "\n".join(parts)


def stored_state(issue: dict | None) -> dict:
    match = STATE_RE.search((issue or {}).get("body") or "")
    return json.loads(match.group(1)) if match else {}


def summary_line(repo: str, current: Result, previous: Result | None) -> str:
    run = current.run
    where = f"{_run_link(run)} at {_sha_link(repo, run['head_sha'])}"
    if current.ok:
        return f"{current.workflow} passed in {where}."
    if current.flaky:
        tests = sum(c.kind == "test" for c in current.retried.values())
        return f"{current.workflow} is flaky in {where}: {_jobs(tests)} failed tests on attempt 1."
    before = {j["name"] for j in previous.failed} if previous else set()
    new = sum(j["name"] not in before for j in current.failed)
    detail = f"{_jobs(len(current.failed))}, {new} new since the previous run"
    return f"{current.workflow} failed in {where}: {detail}."


def reconcile(api: GitHub, *, retry: bool = True) -> str:
    results = {w: finished(api, w, retry=retry) for w in WORKFLOWS}
    issue = api.status_issue()
    state = stored_state(issue)
    current = {w: cur for w, (cur, _) in results.items() if cur is not None}
    changed = [w for w, cur in current.items() if state.get(w) != cur.key]
    failing = [w for w, cur in current.items() if not cur.ok]
    body = render(api.repo, results)
    for w, cur in current.items():
        print(
            f"{w}: {'passed' if cur.ok else 'failed'} in run {cur.run['id']} (attempt {cur.run['run_attempt']})"
        )

    if issue is None or issue["state"] != "open":
        if set(changed) & set(failing):
            created = api.create_issue(body)
            print(f"Opened issue #{created['number']}")
        else:
            print("No open status issue and no new failure.")
    else:
        number = issue["number"]
        news = [
            summary_line(api.repo, current[w], results[w][1])
            for w in changed
            if not current[w].ok or state.get(w, {}).get("ok") is False
        ]
        if changed:
            api.edit_issue(number, body=body)
        if not failing:
            news.append("Every workflow passed on `dev`; closing this issue.")
        if news:
            api.comment(number, "\n\n".join(news))
        if not failing:
            api.edit_issue(number, state="closed", state_reason="completed")
            print(f"Closed issue #{number}")
        else:
            print(f"Issue #{number} {'updated' if changed else 'unchanged'}")

    nightly = current.get("Nightly")
    if nightly is not None and nightly.ok:
        rerun_gates(api, nightly.run["head_sha"])
    return "\n".join(
        f"- {summary_line(api.repo, cur, prev)}"
        if cur
        else f"- {name} has no finished run yet."
        for name, (cur, prev) in results.items()
    )


def rerun_gates(api: GitHub, sha: str) -> None:
    """Rerun ci-ok on pull requests into main whose only failure was the missing Nightly."""
    for pr in api.open_prs_into_main():
        if pr["head"]["sha"] != sha:
            continue
        runs = [
            r
            for r in api.runs_for_sha("CI", sha)
            if r["event"] == "pull_request" and r["status"] == "completed"
        ]
        if not runs:
            continue
        for job in api.jobs(runs[0]):
            steps = {s["name"]: s["conclusion"] for s in job.get("steps") or []}
            if (
                job["name"] == "ci-ok"
                and steps.get(GATE_STEP) == "failure"
                and steps.get(JOBS_STEP) == "success"
            ):
                api.rerun_job(job)
                print(
                    f"Reran ci-ok of pull request #{pr['number']} after Nightly passed on {sha[:9]}"
                )


def gate(api: GitHub, pr: int, sha: str, ref: str, same_repo: bool) -> tuple[bool, str]:
    """Decide whether a pull request into main may pass ci-ok."""
    files = api.pr_files(pr)
    if (
        files
        and len(files) < FILES_LIMIT
        and all(f.startswith(".github/") for f in files)
    ):
        return True, (
            "This pull request changes only `.github/`, so it does not need a Nightly run. "
            "Workflow fixes for `main` would otherwise need a Nightly that the fix itself may repair."
        )
    repo = api.repo
    runs = api.runs_for_sha("Nightly", sha)
    runs = [r for r in runs if not is_deflake(r)]
    running = [r for r in runs if r["status"] != "completed"]
    for run in runs:
        if run["status"] != "completed":
            continue
        result = evaluate(api, "Nightly", run)
        if result is None:
            continue
        where = f"{_run_link(run)} on `{run['head_branch']}` at {_sha_link(repo, sha)}"
        if result.ok:
            return (
                True,
                f"The latest finished Nightly on the head commit passed: {where}.",
            )
        jobs = "\n".join(f"- [{j['name']}]({j['html_url']})" for j in result.failed)
        return False, (
            f"The latest finished Nightly on the head commit failed: {where}."
            + (f" Failed jobs:\n{jobs}" if jobs else "")
            + "\n\nFix the failures on `dev`, then merge the fixed `dev` into `main`."
        )
    lines = [
        f"No finished Nightly run with a verdict exists for the head commit {_sha_link(repo, sha)}."
    ]
    if running:
        lines.append(
            f"A Nightly run on this commit is in progress: {_run_link(running[0])}."
        )
    elif same_repo:
        lines.append(
            "Start one on the pull request's branch, which must still point at this commit:\n\n"
            f"```shell\ngh workflow run nightly.yml --repo {repo} --ref {ref}\n```"
        )
    else:
        lines.append(
            "Nightly runs only on branches of this repository. Push the commit to a branch here "
            "and start Nightly on it with `gh workflow run nightly.yml --ref <branch>`."
        )
    lines.append(
        "When Nightly passes on this commit on `dev`, the reporting workflow reruns "
        "this job. After a Nightly on another branch passes, rerun the failed `ci-ok` job yourself."
    )
    return False, "\n\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "sands-lab/nika")
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="read from GitHub but print every write"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "reconcile", help="retry, then open, update, or close the status issue"
    )
    p = sub.add_parser("gate", help="check the Nightly on a pull request's head commit")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--ref", required=True, help="the pull request's head branch")
    p.add_argument(
        "--fork", action="store_true", help="the head branch is in another repository"
    )
    args = parser.parse_args(argv)

    api = (DryRun if args.dry_run else GitHub)(args.repo)
    if args.command == "reconcile":
        title = "Latest completed checks on `dev`"
        message = reconcile(api)
        ok = True
    else:
        title = "Nightly gate for `main`"
        ok, message = gate(api, args.pr, args.sha, args.ref, not args.fork)
        print(message)
        first = message.splitlines()[0]
        print(f"::notice::{first}" if ok else f"::error::{first}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {title}\n\n{message}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
