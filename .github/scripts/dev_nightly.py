#!/usr/bin/env python3
"""Track the Nightly and CI runs on dev, and gate pull requests into main on Nightly.

``reconcile`` reruns the failed jobs of a first attempt once, then keeps a single
GitHub issue in step with the latest finished run of each workflow on dev. It
derives everything from the run history and the state stored in the issue, so
running it again, or from several triggers, gives the same result.

``gate`` passes a pull request into main only when the latest finished Nightly
on its head commit passed. Pull requests that change only ``.github/`` are exempt.

Both commands call the GitHub API through ``gh`` and need only the standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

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

    def jobs(self, run: dict) -> list[dict]:
        """Jobs of the run's latest attempt; jobs carried over from earlier attempts included."""
        path = f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
        return self._pages(path, "jobs")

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


@dataclass
class Result:
    """The verdict of one finished run."""

    workflow: str
    run: dict
    ok: bool
    failed: list[dict]
    cancelled: int

    @property
    def key(self) -> dict:
        return {
            "run": self.run["id"],
            "attempt": self.run["run_attempt"],
            "ok": self.ok,
        }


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


def evaluate(api: GitHub, workflow: str, run: dict) -> Result | None:
    jobs = [] if run["conclusion"] == "success" else api.jobs(run)
    ok = judge(run, jobs)
    if ok is None:
        return None
    failed = [j for j in jobs if j["conclusion"] in JOB_FAILED]
    cancelled = sum(j["conclusion"] == "cancelled" for j in jobs)
    return Result(workflow, run, ok, failed, cancelled)


def finished(
    api: GitHub, workflow: str, *, retry: bool
) -> tuple[Result | None, Result | None]:
    """The latest and the previous finished run of a workflow on dev.

    When the newest completed run is a failed first attempt, its failed jobs are
    rerun once and it is left out until the rerun finishes. If the rerun cannot
    start, the run counts as finished.
    """
    found: list[Result] = []
    newest = True
    for run in api.runs(workflow):
        if run["status"] != "completed":
            continue
        if (
            newest
            and retry
            and run["run_attempt"] == 1
            and run["conclusion"] in RETRIED
        ):
            newest = False
            if api.rerun_failed(run):
                print(f"{workflow}: reran the failed jobs of {run['html_url']}")
                continue
        newest = False
        result = evaluate(api, workflow, run)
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


def section(
    repo: str, workflow: str, current: Result | None, previous: Result | None
) -> str:
    """The issue body section for one workflow."""
    lines = [f"## {workflow}", ""]
    if current is None:
        return "\n".join(lines + ["No finished run on `dev` yet.", ""])
    run = current.run
    verdict = "Passed" if current.ok else f"Failed ({run['conclusion']})"
    lines.append(
        f"{verdict} in {_run_link(run)} on `dev` at {_sha_link(repo, run['head_sha'])}, updated {run['updated_at']}."
    )
    if previous is None:
        lines.append("No earlier finished run to compare with.")
    else:
        state = (
            "passed" if previous.ok else f"failed with {_jobs(len(previous.failed))}"
        )
        lines.append(
            f"The previous finished run, {_run_link(previous.run)} at "
            f"{_sha_link(repo, previous.run['head_sha'])}, {state}."
        )
    if current.ok:
        return "\n".join(lines + [""])
    before = {j["name"] for j in previous.failed} if previous else set()
    lines.append("")
    if current.failed:
        lines += [
            "| Job | Result | Compared with the previous run |",
            "| --- | --- | --- |",
        ]
        for job in sorted(current.failed, key=lambda j: j["name"]):
            if previous is None:
                change = "no earlier run"
            elif job["name"] in before:
                change = "still failing"
            else:
                change = "new failure"
            lines.append(
                f"| [{job['name']}]({job['html_url']}) | {job['conclusion']} | {change} |"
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
        "the latest finished run of each. A failed first attempt is retried once before it is "
        f"reported. [Report dev CI failures]({workflow_url}) updates this issue after each "
        "run and closes it when both workflows pass.",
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
