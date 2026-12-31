"""Run a documentation review with the runner user's subscription CLIs.

The review runs with Codex CLI. When a reviewer's quota or credits run out, the
same review moves to Claude Code and then to Antigravity CLI; any other failure
stops the review. Each reviewer gets the same prompt; review lessons come from the
runner user's own CLI configuration, not from this repository.

``review_docs.py report <report.json>`` instead validates a hosted Letta review
and publishes it like a fallback review. ``review_docs.py letta-quota
<execution_file>`` reports whether a hosted Letta review stopped because its
model quota or credits ran out.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

# Quota and credit markers that Letta Code treats as non-retryable
# (src/agent/turn-recovery-policy.ts in letta-ai/letta-code).
QUOTA_MARKERS = (
    "agents-limit-exceeded",
    "exceeded-quota",
    "free-usage-exceeded",
    "premium-usage-exceeded",
    "standard-usage-exceeded",
    "basic-usage-exceeded",
    "not-enough-credits",
    "llm_insufficient_credits",
    "hosted model usage limit",
    "out of credits",
    "usage_limit_reached",
    "insufficient_quota",
    # Subscription CLIs: Codex, Claude Code, and Antigravity.
    "hit your usage limit",
    "usage limit reached",
    "hit your limit",
    "out of extra usage",
    "resource_exhausted",
    "quota exceeded",
    "exceeded your current quota",
)
COMMENT_MARKER = "<!-- nika-docs-review -->"
# The comment carries its validated report, so the next review of the PR can
# start from it.
DATA_MARKER = re.compile(r"<!-- nika-docs-review-data:([A-Za-z0-9+/=]+) -->")
VERDICT_FILE = ".docs-review-verdict"
# Credential shapes a published review must never contain.
SECRET_PATTERNS = re.compile(
    r"gh[opsur]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
SECRET_ENV = ("LETTA_API_KEY", "GH_TOKEN", "GITHUB_TOKEN")


SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"type": "integer", "minimum": 1},
                    "severity": {"type": "string", "enum": ["blocking", "optional"]},
                    "reason": {"type": "string"},
                },
                "required": ["file", "line", "severity", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "summary", "findings"],
    "additionalProperties": False,
}


def review_verdict(report: dict, files: list[str]) -> str:
    """Validate the report and reject a passing verdict with blocking findings."""
    if (
        report["verdict"] not in {"PASS", "FAIL"}
        or not isinstance(report["summary"], str)
        or not report["summary"].strip()
    ):
        raise ValueError("The review needs a verdict and summary")
    if not isinstance(report["findings"], list):
        raise ValueError("Review findings must be a list")
    for finding in report["findings"]:
        if (
            finding["file"] not in files
            or type(finding["line"]) is not int
            or finding["line"] < 1
            or finding["severity"] not in {"blocking", "optional"}
            or not isinstance(finding["reason"], str)
            or not finding["reason"].strip()
        ):
            raise ValueError(
                "Each finding needs a selected file, line, severity, and reason"
            )
    if report["verdict"] == "PASS" and any(
        f["severity"] == "blocking" for f in report["findings"]
    ):
        raise ValueError("Review verdict disagrees with its blocking findings")
    return report["verdict"]


def letta_quota_exhausted(events: list) -> bool:
    """Return whether a Letta stream-json run ended on a quota or credit error."""
    errors = [
        e
        for e in events
        if isinstance(e, dict)
        and (e.get("type") == "error" or e.get("is_error") is True)
    ]
    text = json.dumps(errors).lower()
    return any(marker in text for marker in QUOTA_MARKERS)


def review_comment(
    report: dict,
    verdict: str,
    run_url: str,
    reviewer: str,
    baseline: dict | None = None,
) -> str:
    """Format the review as a PR comment grouped by file."""
    body = (
        f"{COMMENT_MARKER}\n## Documentation review: {verdict}\n\n{report['summary']}\n"
    )
    findings = defaultdict(list)
    for finding in sorted(report["findings"], key=lambda f: (f["file"], f["line"])):
        findings[finding["file"]].append(finding)
    for file, items in findings.items():
        body += f"\n### `{file}`\n\n"
        for finding in items:
            body += (
                f"- [{finding['severity']}] line {finding['line']}: "
                f"{finding['reason']}\n"
            )
    run = f" in [this run]({run_url})" if run_url else ""
    return (
        body
        + f"\nReviewed by the {reviewer}{run}.\n"
        + (
            f"<!-- nika-docs-review-data:{encode_review(baseline)} -->\n"
            if baseline
            else ""
        )
    )


def encode_review(baseline: dict) -> str:
    return base64.b64encode(json.dumps(baseline).encode()).decode()


def decode_review(text: str) -> dict | None:
    """Return the review data from a published comment or its encoded payload."""
    match = DATA_MARKER.search(text)
    try:
        data = json.loads(base64.b64decode(match[1] if match else text, validate=True))
    except (ValueError, TypeError):
        return None
    if (
        isinstance(data, dict)
        and isinstance(data.get("reviewed_commit"), str)
        and isinstance(data.get("files"), list)
        and isinstance(data.get("review"), dict)
        and isinstance(data["review"].get("findings"), list)
    ):
        return data
    return None


def credential_files() -> list[Path]:
    """Return the reviewer CLIs' login files for this user."""
    return [
        Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "auth.json",
        Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()
        / ".credentials.json",
        Path("~/.gemini/antigravity-cli/antigravity-oauth-token").expanduser(),
    ]


def known_secrets() -> list[str]:
    """Return this runner's credential values: CI tokens and the reviewer logins."""
    values = [os.environ[name] for name in SECRET_ENV if os.environ.get(name)]
    stack = []
    for path in credential_files():
        try:
            stack.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            pass
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and len(item) >= 20:
            values.append(item)
    return values


def check_no_secrets(report: dict) -> None:
    """Refuse a report that contains a credential, so it never reaches a public comment."""
    text = json.dumps(report)
    if SECRET_PATTERNS.search(text) or any(value in text for value in known_secrets()):
        raise ValueError("The review contains a credential and was not published")


def changed_lines(diff: str) -> tuple[set[int], list[tuple[int, int, int, int]]]:
    """Return the new-side lines a zero-context diff changed, and its hunks."""
    changed, hunks = set(), []
    for match in re.finditer(
        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff, re.M
    ):
        old, old_count, new, new_count = (
            int(match[1]),
            int(match[2] or 1),
            int(match[3]),
            int(match[4] or 1),
        )
        hunks.append((old, old_count, new, new_count))
        # A pure deletion changes the text around where it was removed.
        changed.update(range(new, new + new_count) if new_count else (new, new + 1))
    return changed, hunks


def old_line(line: int, hunks: list[tuple[int, int, int, int]]) -> int:
    """Map an unchanged new-side line to its line number in the earlier revision."""
    offset = 0
    for old, old_count, new, new_count in hunks:
        # A zero count names the line before the insertion or deletion.
        old_end = old + old_count if old_count else old + 1
        new_end = new + new_count if new_count else new + 1
        if new_end <= line:
            offset = old_end - new_end
    return line + offset


def fetch_commit(commit: str, checkout: Path) -> bool:
    """Make a commit available in the checkout, fetching it if needed."""

    def present() -> bool:
        return not subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
            cwd=checkout,
            capture_output=True,
        ).returncode

    if not present():
        subprocess.run(
            ["git", "fetch", "--quiet", "--no-tags", "origin", commit],
            cwd=checkout,
            capture_output=True,
        )
    return present()


def apply_baseline(
    report: dict, files: list[str], commit: str, previous: dict, checkout: Path
) -> dict:
    """Keep blocking findings stable across reviews of the same pull request.

    Text unchanged since the previous validated review keeps that review's
    severity: a blocking finding there stays blocking only when the previous
    review blocked the same place. Other blocking findings on unchanged text
    become optional. Findings on changed text, or on files the previous review
    did not select, are left as they are.
    """
    before = previous["reviewed_commit"]

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=checkout, capture_output=True, text=True
        )

    if not fetch_commit(before, checkout):
        print(
            f"The previously reviewed commit {before} is unavailable; reviewing without it."
        )
        return report
    earlier = defaultdict(list)
    for finding in previous["review"]["findings"]:
        if finding.get("severity") == "blocking":
            earlier[finding.get("file")].append(finding.get("line"))
    findings = []
    for finding in report["findings"]:
        file, line = finding["file"], finding["line"]
        if finding["severity"] == "blocking" and file in previous["files"]:
            diff = git("diff", "-U0", before, commit, "--", file).stdout
            changed, hunks = changed_lines(diff)
            if line not in changed and not any(
                isinstance(seen, int) and abs(seen - old_line(line, hunks)) <= 2
                for seen in earlier[file]
            ):
                finding = {
                    **finding,
                    "severity": "optional",
                    "reason": finding["reason"]
                    + f" (Optional: this text is unchanged since the review of {before[:12]}, which did not block it.)",
                }
        findings.append(finding)
    blocking = any(f["severity"] == "blocking" for f in findings)
    return {**report, "verdict": "FAIL" if blocking else "PASS", "findings": findings}


def publish(
    report: dict,
    files: list[str],
    reviewer: str,
    commit: str | None = None,
    previous: dict | None = None,
    checkout: Path = Path("."),
) -> dict:
    """Validate a review, then write its verdict, PR comment, and job summary."""
    review_verdict(report, files)
    if commit and previous:
        report = apply_baseline(report, files, commit, previous, checkout)
    verdict = review_verdict(report, files)
    check_no_secrets(report)
    Path(VERDICT_FILE).write_text(verdict + "\n")
    baseline = (
        {"reviewed_commit": commit, "files": files, "review": report}
        if commit
        else None
    )
    comment = review_comment(
        report, verdict, os.environ.get("REVIEW_RUN_URL", ""), reviewer, baseline
    )
    if os.environ.get("REVIEW_COMMENT"):
        Path(os.environ["REVIEW_COMMENT"]).write_text(comment)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
            stream.write(comment)
    print(comment)
    return report


def previous_review() -> dict | None:
    """Return the previous validated review of this pull request, if any."""
    return decode_review(os.environ.get("REVIEW_PREVIOUS", ""))


def quota_exhausted(transcript: str) -> bool:
    """Return whether a failed reviewer's output ends on a quota or credit error."""
    tail = transcript[-4000:].lower()
    return any(marker in tail for marker in QUOTA_MARKERS)


class ReviewerUnavailable(Exception):
    """The reviewer CLI is not installed or is out of quota; try the next one."""


def run_reviewer(command: list[str], stdin: str, environment: dict, log: Path) -> str:
    """Run a reviewer CLI, keep its transcript in ``log``, and return its stdout."""
    try:
        process = subprocess.run(
            command, input=stdin, text=True, env=environment, capture_output=True
        )
    except FileNotFoundError as error:
        raise ReviewerUnavailable(f"{command[0]} is not installed") from error
    transcript = process.stdout + process.stderr
    log.write_text(transcript)
    if process.returncode == 0:
        return process.stdout
    if quota_exhausted(transcript):
        raise ReviewerUnavailable(f"its quota or credits ran out; see {log}")
    sys.exit(
        f"{command[0]} exited with status {process.returncode}; "
        f"its transcript stays on the runner at {log}"
    )


def structured_output(stdout: str, log: Path) -> dict:
    """Return the schema-checked report from a Claude Code or Antigravity result."""
    try:
        report = json.loads(stdout)["structured_output"]
    except (ValueError, KeyError, TypeError):
        report = None
    if isinstance(report, dict):
        return report
    if quota_exhausted(stdout):
        raise ReviewerUnavailable(f"its quota or credits ran out; see {log}")
    sys.exit(
        f"The reviewer returned no report; its transcript stays on the runner at {log}"
    )


def review_with_codex(prompt: str, commands: list[str], log: Path, work: Path) -> dict:
    response = work / "codex-response.json"
    schema = work / "schema.json"
    schema.write_text(json.dumps(SCHEMA))
    run_reviewer(
        [
            "codex",
            "--no-daemon",
            "exec",
            "--model",
            "gpt-6.2-sol",
            "--config",
            "model_reasoning_effort=medium",
            "--sandbox",
            "read-only",
            "--ephemeral",
            "--color",
            "never",
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(response),
            "-",
        ],
        prompt,
        reviewer_environment(),
        log,
    )
    return json.loads(response.read_text())


def review_with_claude(prompt: str, commands: list[str], log: Path, work: Path) -> dict:
    # Read-only tools; Bash runs only the review's git commands.
    allowed = [f"Bash({command})" for command in commands]
    allowed += [f"mcp__agent-memory__{tool}" for tool in MEMORY_TOOLS]
    stdout = run_reviewer(
        [
            "claude",
            "--print",
            "--model",
            "claude-sonnet-5-5",
            "--effort",
            "medium",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(SCHEMA),
            "--tools",
            "Read,Grep,Glob,Bash",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            *allowed,
        ],
        prompt,
        reviewer_environment(),
        log,
    )
    return structured_output(stdout, log)


def review_with_antigravity(
    prompt: str, commands: list[str], log: Path, work: Path
) -> dict:
    schema = work / "schema.json"
    schema.write_text(json.dumps(SCHEMA))
    # Headless Antigravity denies tool calls without an allow rule. Command rules
    # match the exact command text.
    allowed = ["read_file(*)", *[f"command({command})" for command in commands]]
    allowed += [f"mcp(agent-memory/{tool})" for tool in MEMORY_TOOLS]
    stdout = run_reviewer(
        [
            "agy",
            "--model",
            "gemini-4-neon-medium",
            "--sandbox",
            "--settings",
            json.dumps({"permissions": {"allow": allowed}}),
            "--json-schema",
            str(schema),
            "--output-format",
            "json",
            f"--print={prompt}",
        ],
        "",
        reviewer_environment(),
        log,
    )
    return structured_output(stdout, log)


def reviewer_environment() -> dict:
    """Return the environment for reviewer CLIs, without CI credentials."""
    environment = os.environ.copy()
    for name in SECRET_ENV:
        environment.pop(name, None)
    return environment


# Read-only tools of the memory server that a runner user's own CLI instructions
# may point reviewers to. Allowing them has no effect where no such server exists.
MEMORY_TOOLS = ("memory_list", "memory_read", "memory_search")
# Fallback order. Each reviewer uses its own subscription login and quota, with a
# mid-tier everyday model at medium effort.
REVIEWERS = (
    ("codex", "Codex", review_with_codex),
    ("claude", "Claude Code", review_with_claude),
    ("agy", "Antigravity", review_with_antigravity),
)


def review(prompt: str, commands: list[str], output: Path) -> tuple[dict, str]:
    """Return the first available reviewer's report and that reviewer's name."""
    with tempfile.TemporaryDirectory(prefix="nika-docs-review-") as work:
        for name, label, reviewer in REVIEWERS:
            # Transcripts can echo files the reviewer read, so they stay on the
            # runner instead of the public job log.
            log = output.with_suffix(f".{name}.log")
            try:
                return reviewer(prompt, commands, log, Path(work)), label
            except ReviewerUnavailable as reason:
                print(f"{label} cannot review: {reason}. Trying the next reviewer.")
    sys.exit("No reviewer is available: each one is missing or out of quota.")


def review_local_branch(base_ref: str) -> int:
    """Review HEAD merged into the local base ref and retain the report by tree."""

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], text=True).rstrip("\n")

    head = git("rev-parse", "--verify", "HEAD^{commit}")
    base = git("rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}")
    changed = git(
        "diff", "--name-only", "-z", "--diff-filter=ACMRT", f"{base}...{head}"
    )
    files = [
        file
        for file in changed.split("\0")
        if not file.startswith("specs/")
        and (file.startswith("docs/") or Path(file).name == "README.md")
    ]
    if not files:
        print("No changed documentation in the committed branch.")
        return 0
    tree = git("merge-tree", "--write-tree", base, head)
    merge = git(
        "commit-tree", tree, "-p", base, "-p", head, "-m", "Local documentation review"
    )
    reports = (
        Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        / "nika-docs-reports"
        / tree
    )
    reports.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(dir=reports)) / "report.json"
    # The branch's latest report is the baseline for its next review.
    branch = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    latest = reports.parent / "branches" / f"{branch.replace('/', '%2F')}.json"
    previous = latest.read_text() if branch and latest.is_file() else ""
    environment = dict(
        os.environ,
        REVIEW_FILES=json.dumps(files),
        REVIEW_BASE=base,
        REVIEW_HEAD=head,
        REVIEW_COMMIT=merge,
        REVIEW_OUTPUT=str(output),
        REVIEW_PREVIOUS=base64.b64encode(previous.encode()).decode(),
    )
    for name in ("REVIEW_COMMENT", "GITHUB_STEP_SUMMARY", "REVIEW_RUN_URL"):
        environment.pop(name, None)
    print(f"Local review of tree {tree}. Report: {output}", flush=True)
    with tempfile.TemporaryDirectory(prefix="nika-docs-merge-") as directory:
        checkout = Path(directory) / "pr"
        git("worktree", "add", "--detach", "--quiet", str(checkout), merge)
        try:
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve())],
                cwd=checkout,
                env=environment,
                check=True,
            )
        finally:
            git("worktree", "remove", "--force", str(checkout))
    if branch:
        latest.parent.mkdir(exist_ok=True)
        latest.write_text(output.read_text())
    return int(json.loads(output.read_text())["review"]["verdict"] != "PASS")


def main() -> None:
    if sys.argv[1:2] == ["local"]:
        parser = argparse.ArgumentParser(
            description="Review a committed branch against its PR base."
        )
        parser.add_argument("base", nargs="?", default="origin/dev")
        sys.exit(review_local_branch(parser.parse_args(sys.argv[2:]).base))
    if sys.argv[1:2] == ["report"]:
        try:
            report = json.loads(Path(sys.argv[2]).read_text())
            publish(
                report,
                json.loads(os.environ["REVIEW_FILES"]),
                "hosted Letta reviewer",
                os.environ.get("REVIEW_COMMIT"),
                previous_review(),
                Path(os.environ.get("REVIEW_CHECKOUT", ".")),
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            sys.exit(f"The hosted review report is missing or invalid: {error}")
        return
    if sys.argv[1:2] == ["letta-quota"]:
        path = Path(sys.argv[2])
        events = json.loads(path.read_text()) if path.is_file() else []
        print("true" if letta_quota_exhausted(events) else "false")
        return
    files = json.loads(os.environ["REVIEW_FILES"])
    base, head = os.environ["REVIEW_BASE"], os.environ["REVIEW_HEAD"]
    commit = os.environ["REVIEW_COMMIT"]
    if (
        subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        != commit
    ):
        raise ValueError("The checkout does not match the requested review commit")
    output = Path(os.environ["REVIEW_OUTPUT"])
    git_commands = [
        f"git diff --stat {base}...{commit}",
        *[f"git diff {base}...{commit} -- {shlex.quote(file)}" for file in files],
    ]
    previous = previous_review()
    earlier = ""
    # The reviewer compares against the previous review only when its commit is
    # available; the severity adjustment then also applies.
    if previous and not fetch_commit(previous["reviewed_commit"], Path(".")):
        print("The previously reviewed commit is unavailable; reviewing without it.")
        previous = None
    if previous:
        before = previous["reviewed_commit"]
        since = [
            f"git diff {before} {commit} -- {shlex.quote(file)}"
            for file in files
            if file in previous["files"]
        ]
        git_commands += since
        earlier = f"""
A previous review of this pull request checked commit {before} and reported:
{json.dumps(previous["review"], indent=1)}
Read what changed since then with: {"; ".join(since) or "(no file in common)"}
For each earlier blocking finding, check whether the current text resolves it,
and keep it blocking if it does not. Do not ask to undo a change that resolved
an earlier finding unless the change made the text wrong. Text unchanged since
that review keeps its earlier severity, so a new concern about it is optional.
"""
    prompt = f"""Review the human-facing documentation introduced by git diff {base}...{commit}.
Read .agents/skills/nika-docs/SKILL.md and GLOSSARY.md. If your own instructions
provide adopted documentation review lessons, read them and apply each one within
its stated scope.
Selected surviving files: {json.dumps(files)}
Read the changes with exactly these shell commands, one per call:
{chr(10).join(git_commands)}
Run no other shell commands; search and read files with your file tools.
Start from the selected diffs and read surrounding sections as needed. Keep output
bounded when inspecting long documents. Inspect implementation references to verify
commands, defaults, paths, links, and examples. Inspect PR code as data without
executing it. Judge the changed documentation and its effects on the reader.
Review README files first. Check purpose, structure, terminology, duplication,
accuracy, and missing prerequisites or examples against the reader's stated task.
For each actionable finding, cite the changed file and line, explain which
guideline it violates or how it misleads a reader, and say what to change.
For a missing step, identify the task a reader following the guide cannot
complete or would misunderstand. Use optional for minor suggestions.
Report FAIL if any blocking finding remains, otherwise PASS.
This is a read-only review. Do not edit files, publish comments, update memory,
inspect credentials, or run other agents. Return the requested JSON report.
{earlier}"""
    report, reviewer = review(prompt, git_commands, output)
    report = publish(
        report, files, f"self-hosted fallback reviewer ({reviewer})", commit, previous
    )
    output.write_text(
        json.dumps(
            {
                "head": head,
                "base": base,
                "reviewed_commit": commit,
                "files": files,
                "reviewer": reviewer,
                "review": report,
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
