"""GitHub Actions entry point for paired validation and transcript review."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from nika.audit.fetch import TrajectoryPendingError, fetch_trajectories
from nika.audit.review import load_issue_file
from nika.audit.review_run import review_trajectories
from nika.audit.runner import render_markdown, write_report
from nika.audit.trace import load_trial, trial_dirs
from nika.evaluator.score_status import PRIMARY_METRIC
from nika.workflows.leaderboard.issues import ValidationIssue
from nika.workflows.leaderboard.schema import PackageIdentity
from nika.workflows.leaderboard.secrets import reject_package_symlinks, scan_package_dir
from nika.workflows.leaderboard.validate import validate_leaderboard_submission

REVIEW_COMMAND = (
    "codex exec --ignore-user-config --ephemeral --skip-git-repo-check "
    "--sandbox read-only --disable shell_tool --disable unified_exec "
    "--model gpt-6-luna -"
)


def publish_proposals(
    package: Path, source: dict, review: Path, trajectories: Path
) -> None:
    """Open deduplicated candidate issues and a draft knowledge PR."""
    summary = json.loads((review / "summary.json").read_text())
    if not summary["complete"] or not summary["written"]:
        return
    # Publication uses the runner operator's configured gh account, not the caller's token.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GH_TOKEN", "GITHUB_TOKEN", "HF_TOKEN"}
    }
    target = "sands-lab/nika"
    branch = f"bot/audit/{source['path'].split('/')[1]}/{package.name}-{source['revision'][:12]}"

    def gh(*args: str) -> str:
        return subprocess.check_output(["gh", *args], env=env, text=True).strip()

    prs = json.loads(
        gh(
            "pr",
            "list",
            "--repo",
            target,
            "--state",
            "all",
            "--head",
            branch,
            "--json",
            "state,url",
        )
    )
    if any(pr["state"] != "OPEN" for pr in prs):
        return
    with tempfile.TemporaryDirectory(prefix="nika-audit-proposal-") as directory:
        checkout = Path(directory) / "nika"

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "credential.helper=!gh auth git-credential",
                    *args,
                ],
                cwd=checkout if checkout.exists() else directory,
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

        git(
            "clone",
            "--filter=blob:none",
            "--single-branch",
            "--branch",
            "dev",
            f"https://github.com/{target}.git",
            str(checkout),
        )
        if git("ls-remote", "--heads", "origin", branch).stdout.strip():
            git("fetch", "origin", branch)
            git("switch", "-c", branch, "FETCH_HEAD")
        else:
            git("switch", "-c", branch)
        git("config", "user.name", "Zhihao Wang")
        git("config", "user.email", "zhihao.wang@kaust.edu.sa")
        candidates = [
            load_issue_file(review / "kb/issues" / f"{name}.yaml")
            for name in sorted(set(summary["written"]))
        ]
        for issue in candidates:
            relative = Path("src/nika/audit/kb_data/issues") / f"{issue.id}.yaml"
            destination = checkout / relative
            if not destination.exists():
                shutil.copy2(review / "kb/issues" / destination.name, destination)
                git("add", str(relative))
        staged = git("diff", "--cached", "--name-only").stdout.strip()
        if staged:
            git(
                "commit",
                "-m",
                f"feat(audit): propose knowledge from {package.name}",
                "-m",
                "Generated candidate rules require maintainer evidence review.",
                "-m",
                "Co-authored-by: Codex <codex@openai.com>",
            )
            git("push", "origin", f"HEAD:refs/heads/{branch}")
        elif not prs:
            # A prior push may have succeeded before PR creation failed.
            if not git("diff", "origin/dev...HEAD", "--name-only").stdout.strip():
                return
        proposals = review / "proposals"
        proposals.mkdir(exist_ok=True)
        run = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        dataset = f"https://huggingface.co/datasets/{source['repo']}/tree/{source['revision']}/{source['path']}"
        links = []
        trials = {path.name: path for path in trial_dirs(trajectories)}
        for issue in candidates:
            marker = f"<!-- nika-audit:{issue.id} -->"
            found = json.loads(
                gh(
                    "issue",
                    "list",
                    "--repo",
                    target,
                    "--state",
                    "all",
                    "--search",
                    f"{issue.id} in:body",
                    "--json",
                    "body,url",
                    "--limit",
                    "100",
                )
            )
            existing = next(
                (row["url"] for row in found if marker in row["body"]), None
            )
            body = proposals / f"{issue.id}.md"
            excerpts = []
            for ref in issue.provenance.refs[:5]:
                trial, _, step = ref.rpartition(":")
                if trial in trials and step.isdigit():
                    observed = load_trial(trials[trial]).steps
                    if int(step) < len(observed):
                        excerpts.append(
                            f"`{ref}` (JSON-escaped excerpt):\n```json\n{json.dumps(observed[int(step)].text[:600])}\n```"
                        )
            body.write_text(
                f"{marker}\nCandidate `{issue.id}` requires maintainer review.\n\n"
                f"{issue.summary}\n\n[Immutable trajectories]({dataset}) · [Audit evidence]({run})\n\n"
                + "References:\n"
                + "\n".join(f"- `{ref}`" for ref in issue.provenance.refs)
                + "\n\n"
                + "\n\n".join(excerpts)
                + "\n\nThe proposed detector and its scope are included in the linked knowledge PR.\n"
            )
            links.append(
                existing
                or gh(
                    "issue",
                    "create",
                    "--repo",
                    target,
                    "--title",
                    f"[audit proposal] {issue.title}",
                    "--body-file",
                    str(body),
                )
            )
        body = proposals / "pull-request.md"
        body.write_text(
            f"Propose trajectory-audit knowledge from `{package.name}`.\n\n[Source]({dataset}) · [Audit evidence]({run})\n\n"
            + "\n".join(f"Refs {link}" for link in links)
            + "\n\nVerify the cited steps and detector scope before accepting these rules.\n"
        )
        if prs:
            update = proposals / "pr-update.json"
            update.write_text(json.dumps({"body": body.read_text()}))
            gh(
                "api",
                "--method",
                "PATCH",
                f"repos/{target}/pulls/{prs[0]['url'].rsplit('/', 1)[1]}",
                "--input",
                str(update),
            )
            update.unlink()
        else:
            gh(
                "pr",
                "create",
                "--repo",
                target,
                "--base",
                "dev",
                "--head",
                branch,
                "--draft",
                "--title",
                f"feat(audit): review knowledge from {package.name}",
                "--body-file",
                str(body),
            )


def audit_package(
    package: Path,
    out: Path,
    repo: Path,
    *,
    trajectories_repo: str,
    revision: str | None = None,
    review: bool = False,
    github_output: Path | None = None,
    should_publish_proposals: bool | None = None,
) -> bool:
    """Fetch one immutable package and run a CI stage against its trajectories."""
    if github_output is None and os.environ.get("GITHUB_OUTPUT"):
        github_output = Path(os.environ["GITHUB_OUTPUT"])
    if should_publish_proposals is None:
        should_publish_proposals = (
            os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("AUDIT_PUBLISH_PROPOSALS") == "true"
        )
    reject_package_symlinks(package)
    identity = PackageIdentity.model_validate(
        yaml.safe_load((package / "results/identity.yaml").read_text())
    )
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nika-audit-input-") as directory:
        root = Path(directory)
        deadline = time.monotonic() + 600
        while True:
            try:
                trajectories = fetch_trajectories(
                    package.name,
                    identity.benchmark.version,
                    root,
                    repo=trajectories_repo,
                    revision=revision,
                )
                break
            except TrajectoryPendingError:
                if review or time.monotonic() >= deadline:
                    raise
                print("Waiting for the paired trajectories upload.", flush=True)
                time.sleep(30)
        reject_package_symlinks(trajectories)
        source = json.loads((root / "fetch-source.json").read_text())
        (out / "source.json").write_text(json.dumps(source, indent=2) + "\n")
        _write_github_output(github_output, f"revision={source['revision']}\n")
        if review:
            summary = review_trajectories(
                trajectories,
                out / "review",
                command=REVIEW_COMMAND,
                repo=repo,
                workers=min(8, os.cpu_count() or 1),
            )
            if should_publish_proposals:
                publish_proposals(package, source, out / "review", trajectories)
            return summary["complete"]
        report = validate_leaderboard_submission(
            package,
            trajectories_dir=trajectories,
            audit_repo=repo,
        )
        snapshot = package / "audit.json"
        if report.audit is not None and snapshot.is_file():
            try:
                saved = json.loads(snapshot.read_text())
            except ValueError:
                saved = None
            if not _audit_snapshot_ok(saved, report.audit):
                report.issues.append(ValidationIssue("ERROR_TRAJECTORY_AUDIT"))
        if github_output is not None:
            reviewable = report.audit is not None and not scan_package_dir(package)
            _write_github_output(
                github_output, f"reviewable={str(reviewable).lower()}\n"
            )
        (out / "validation.json").write_text(
            json.dumps(
                {
                    "ok": report.ok,
                    "errors": report.errors,
                    "warnings": report.warnings,
                },
                indent=2,
            )
            + "\n"
        )
        text = "\n".join(report.errors + report.warnings)
        if report.audit is not None:
            report.audit["trajectory_source"] = source
            report.audit["auditor_commit"] = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()
            write_report(report.audit, out / "audit.json")
            text += "\n" + render_markdown(report.audit)
        (out / "summary.md").write_text(text + "\n")
        print(text)
        return report.ok


def _audit_snapshot_ok(saved: Any, audit: dict[str, Any]) -> bool:
    """Whether the packaged audit hides nothing that the CI audit flags.

    The submitter may have audited with an older knowledge base, so the two
    reports can differ. The packaged one is published with the entry, so it
    must cite every blocking hit the CI audit finds and must not claim a higher
    audited score. Legacy reports without ``kb_revision`` are never published.
    """
    if not isinstance(saved, dict):
        return False
    if "kb_revision" not in saved:
        return True
    try:
        cited = {
            (trial, hit["rule"])
            for trial, hits in saved["flagged_trials"].items()
            for hit in hits
        }
        primary = audit["scores"].get("primary_metric", PRIMARY_METRIC)
        if saved["scores"].get("primary_metric", PRIMARY_METRIC) != primary:
            return False
        claimed = saved["scores"][f"{primary}_audited"]
    except (AttributeError, KeyError, TypeError):
        return False
    required = {
        (trial, hit["rule"])
        for trial, hits in audit["flagged_trials"].items()
        for hit in hits
    }
    actual = audit["scores"][f"{primary}_audited"]
    if not required <= cited:
        return False
    if actual is None:
        return claimed is None
    return isinstance(claimed, (int, float)) and claimed <= actual + 1e-4


@dataclass(frozen=True)
class AuditCiConfig:
    """Environment configuration for the GitHub Actions leaderboard audit job."""

    package: Path
    out_dir: Path
    nika_root: Path
    trajectories_repo: str
    revision: str | None
    review: bool
    github_output: Path | None = None
    publish_proposals: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AuditCiConfig:
        source = os.environ if env is None else env
        root = Path(source["SCORES_ROOT"]).resolve()
        package = (root / source["PACKAGE"]).resolve()
        if not package.is_relative_to(root) or not package.is_dir():
            raise ValueError(
                "Scores package must be a directory inside the scores checkout."
            )
        review = source["AUDIT_STAGE"] == "review"
        revision = source.get("TRAJECTORY_REVISION") or None
        if review and not revision:
            raise ValueError("Model review requires the validated trajectory revision.")
        gh_out = source.get("GITHUB_OUTPUT")
        return cls(
            package=package,
            out_dir=Path(source["AUDIT_OUT"]),
            nika_root=Path(source["NIKA_ROOT"]),
            trajectories_repo=source["TRAJECTORIES_REPO"],
            revision=revision,
            review=review,
            github_output=Path(gh_out) if gh_out else None,
            publish_proposals=(
                source.get("GITHUB_ACTIONS") == "true"
                and source.get("AUDIT_PUBLISH_PROPOSALS") == "true"
            ),
        )


def _write_github_output(path: Path | None, line: str) -> None:
    if path is not None:
        with path.open("a", encoding="utf-8") as output:
            output.write(line)


def main() -> int:
    cfg = AuditCiConfig.from_env()
    ok = audit_package(
        cfg.package,
        cfg.out_dir,
        cfg.nika_root,
        trajectories_repo=cfg.trajectories_repo,
        revision=cfg.revision,
        review=cfg.review,
        github_output=cfg.github_output,
        should_publish_proposals=cfg.publish_proposals,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
