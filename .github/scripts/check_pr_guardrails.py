#!/usr/bin/env python3
"""Check a pull request diff for test weakening, ratchet growth, and new interfaces.

Usage:
  check_pr_guardrails.py --base REV --head REV [--labels a,b] [--pr-body TEXT_OR_FILE]
                         [--strict-spec-scope]

The script compares the merge base of REV and HEAD with HEAD. Each finding names
the label that overrides it after maintainer approval. Spec-scope findings are
notices unless --strict-spec-scope is set. Exit status 1 means a check failed.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

TEST_LABEL = "test-change-approved"
RELEASE_LABEL = "release-approved"
INTERFACE_LABEL = "interface-approved"
OVERRIDE_LABEL = "guardrail-override"

BOUNDARIES = "tests/ci/test_authoring_boundaries.py"
WEAKENING_CALLS = frozenset(
    {
        "pytest.skip",
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.xfail",
        "pytest.mark.xfail",
        "pytest.importorskip",
    }
)
GENERATED_PREFIX = "specs/generated/"
RELEASES = "benchmark/releases/"
# A ratchet constant whose value is not a literal, so the check cannot compare it.
UNPARSEABLE = object()
# A generated file may change when one of these changes in the same diff.
GENERATOR_INPUTS = (
    "scripts/failure_sources.py",
    "scripts/render_coverage_matrix.py",
    "specs/failure-sources.json",
    "src/",
    "benchmark/",
)
# Module constant -> how it may change. Counts and sets only shrink.
RATCHETS = {
    "MAX_SOURCE_LINES": "max",
    "KNOWN_UPWARD_IMPORTS": "members",
    "FAILURE_SHARED_PACKAGES": "members",
    "PACKAGE_FORBIDDEN_IMPORTS": "kept-pairs",
    "REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS": "pairs",
    "REVIEWED_DYNAMIC_IMPORTS": "sum",
    "HOST_PATH_BASELINE": "sum",
}
ENV_NAME = re.compile(r"\bNIKA_[A-Z0-9_]+")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Change:
    """One file in the diff. ``old`` is None for an added file."""

    status: str
    old: str | None
    new: str | None

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(p for p in dict.fromkeys((self.old, self.new)) if p)


@dataclass(frozen=True)
class Finding:
    check: str
    message: str
    label: str | None = None
    blocking: bool = True


class Diff:
    """Read files and changes between the merge base and the head revision."""

    def __init__(self, base: str, head: str, cwd: str = ".") -> None:
        self.cwd = cwd
        self.head = self.git("rev-parse", head).strip()
        self.base = self.git("merge-base", base, self.head).strip()
        self.changes = self._changes()
        self.changed = {path for change in self.changes for path in change.paths}

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.cwd, check=True, capture_output=True, text=True
        ).stdout

    def _changes(self) -> list[Change]:
        out = self.git("diff", "--name-status", "-M", "-z", self.base, self.head)
        tokens = out.split("\0")
        changes, i = [], 0
        while i < len(tokens) and tokens[i]:
            status = tokens[i][0]
            if status in "RC":
                old, new = tokens[i + 1], tokens[i + 2]
                changes.append(Change(status, old if status == "R" else None, new))
                i += 3
                continue
            path = tokens[i + 1]
            changes.append(
                Change(
                    status,
                    None if status == "A" else path,
                    None if status == "D" else path,
                )
            )
            i += 2
        return changes

    def read(self, rev: str, path: str | None) -> str:
        if path is None:
            return ""
        try:
            return self.git("show", f"{rev}:{path}")
        except subprocess.CalledProcessError:
            return ""

    def texts(self, change: Change) -> tuple[str, str]:
        return self.read(self.base, change.old), self.read(self.head, change.new)

    def exists_at_base(self, path: str) -> bool:
        return bool(self.git("ls-tree", "--name-only", self.base, "--", path).strip())

    def hunks(self, path: str) -> tuple[list[str], list[tuple[int, str]]]:
        """Removed lines, and head line numbers with text of added lines."""
        patch = self.git("diff", "-U0", self.base, self.head, "--", path)
        removed, added, line = [], [], None
        for raw in patch.splitlines():
            if match := HUNK.match(raw):
                line = int(match.group(1))
            elif line is None:
                continue  # File headers come before the first hunk.
            elif raw.startswith("+"):
                added.append((line, raw[1:]))
                line += 1
            elif raw.startswith("-"):
                removed.append(raw[1:])
        return removed, added

    def commit_messages(self) -> str:
        return self.git("log", "--format=%B", f"{self.base}..{self.head}")

    def tree(self, rev: str, prefix: str) -> list[str]:
        out = self.git("ls-tree", "-r", "--name-only", rev, "--", prefix)
        return out.splitlines()


def _fix(what: str, fix: str, rule: str, label: str | None = None) -> str:
    text = f"{what}\nFix: {fix}.\nRule: {rule}."
    if label:
        text += f"\nOverride: a maintainer applies label '{label}'."
    return text


def _dotted(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def python_facts(text: str) -> tuple[Counter[str], Counter[str]]:
    """Count weakening calls and test function names in Python source."""
    weak: Counter[str] = Counter()
    tests: Counter[str] = Counter()
    if not text:
        return weak, tests
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return weak, tests
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _dotted(node) in WEAKENING_CALLS:
            weak[_dotted(node)] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                tests[node.name] += 1
    return weak, tests


def check_test_weakening(diff: Diff) -> Iterator[Finding]:
    weak_delta: dict[str, Counter[str]] = {}
    base_tests: Counter[str] = Counter()
    head_tests: Counter[str] = Counter()
    for change in diff.changes:
        if not any(p.startswith("tests/") and p.endswith(".py") for p in change.paths):
            continue
        old_text, new_text = diff.texts(change)
        old_weak, old_tests = python_facts(old_text)
        new_weak, new_tests = python_facts(new_text)
        base_tests.update(old_tests)
        head_tests.update(new_tests)
        delta = Counter(new_weak)
        delta.subtract(old_weak)
        weak_delta[change.new or change.old or ""] = delta
    totals: Counter[str] = Counter()
    for delta in weak_delta.values():
        totals.update(delta)
    for call in sorted(name for name, count in totals.items() if count > 0):
        files = sorted(p for p, d in weak_delta.items() if d[call] > 0)
        yield Finding(
            "test-weakening",
            _fix(
                f"The diff adds {totals[call]} {call} use(s) in {', '.join(files)}.",
                "make the code pass the test. If the test is wrong, explain why in "
                "the PR body under 'Test changes' and ask a maintainer to review it",
                "AGENTS.md (Do not weaken tests to make a change pass)",
                TEST_LABEL,
            ),
            TEST_LABEL,
        )
    if sum(head_tests.values()) < sum(base_tests.values()):
        removed = sorted((base_tests - head_tests).elements())
        yield Finding(
            "test-weakening",
            _fix(
                f"The diff removes {sum(base_tests.values()) - sum(head_tests.values())}"
                f" test function(s) net. Missing names: {', '.join(removed)}.",
                "keep the tests, or move them to another file under tests/. If a "
                "removed feature makes them obsolete, list them under 'Test changes'",
                "AGENTS.md (Do not weaken tests to make a change pass)",
                TEST_LABEL,
            ),
            TEST_LABEL,
        )


def _only_engine_tag(diff: Diff, path: str) -> bool:
    removed, added = diff.hunks(path)
    tag = re.compile(r"^\s+tag:\s*\S+\s*$")
    if not added or not all(tag.match(text) for text in removed):
        return False
    lines = diff.read(diff.head, path).splitlines()
    for number, text in added:
        if not tag.match(text):
            return False
        parents = [ln for ln in lines[: number - 1] if ln and not ln[0].isspace()]
        if not parents or parents[-1].rstrip() != "engine:":
            return False
    return True


def _published_edit(path: str, rule: str) -> Finding:
    return Finding(
        "protected-artifacts",
        _fix(
            f"{path} edits a published release. Published releases do "
            "not change, except the engine.tag value in RELEASE.yaml.",
            "revert this edit and publish a new release version instead",
            rule,
            OVERRIDE_LABEL,
        ),
        OVERRIDE_LABEL,
    )


def check_protected(diff: Diff) -> Iterator[Finding]:
    rule = "VERSIONING.md and AGENTS.md (Benchmark contracts)"
    for change in diff.changes:
        path = change.new or change.old or ""
        if change.status == "R" and (change.old or "").startswith(RELEASES):
            # Moving a file out of a published release removes it from that release.
            yield _published_edit(change.old or "", rule)
            if not path.startswith(RELEASES):
                continue
        if path.startswith(RELEASES):
            release_dir = "/".join(path.split("/")[:3])
            new_release = change.status in "ARC" and not diff.exists_at_base(
                release_dir
            )
            retag = (
                change.status == "M"
                and path.endswith("/RELEASE.yaml")
                and _only_engine_tag(diff, path)
            )
            if new_release or retag:
                yield Finding(
                    "protected-artifacts",
                    _fix(
                        f"{path} changes a benchmark release.",
                        "add a release only with maintainer approval. Use "
                        "'uv run nika benchmark generate' for derived release data",
                        rule,
                        RELEASE_LABEL,
                    ),
                    RELEASE_LABEL,
                )
            else:
                yield _published_edit(path, rule)
        elif path.startswith("tests/fixtures/benchmark/engines/"):
            yield Finding(
                "protected-artifacts",
                _fix(
                    f"{path} edits a pinned release engine fixture.",
                    "revert this edit. Engine fixtures record published engines",
                    rule,
                    RELEASE_LABEL,
                ),
                RELEASE_LABEL,
            )
        elif path.startswith(GENERATED_PREFIX) and not any(
            other.startswith(GENERATOR_INPUTS) for other in diff.changed
        ):
            yield Finding(
                "protected-artifacts",
                _fix(
                    f"{path} changed, but no generator script or generator input "
                    "changed. This looks like a hand edit.",
                    "revert the edit and run 'uv run python "
                    "scripts/render_coverage_matrix.py --write-docs' or 'uv run python "
                    "scripts/failure_sources.py --write-docs'. The contract tests in "
                    "tests/documentation fail when a generated file differs",
                    "AGENTS.md (Benchmark contracts)",
                    RELEASE_LABEL,
                ),
                RELEASE_LABEL,
            )


def module_constant(text: str, name: str) -> object | None:
    """Return the literal value of a module-level constant.

    Return None when the constant is missing and ``UNPARSEABLE`` when its value
    is not a literal, such as ``set(names)``.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            if isinstance(value, ast.Call) and _dotted(value.func) == "set":
                if value.keywords or len(value.args) > 1:
                    return UNPARSEABLE
                if not value.args:
                    return set()
                value = value.args[0]
                wrap = set
            else:
                wrap = None
            try:
                literal = ast.literal_eval(value)
                return wrap(literal) if wrap else literal
            except (ValueError, TypeError, SyntaxError):
                return UNPARSEABLE
    return None


def _pairs(value: object) -> set[tuple[str, str]]:
    if not isinstance(value, dict):
        return set()
    return {(key, item) for key, items in value.items() for item in items}


def _ratchet_growth(kind: str, old: object, new: object) -> str | None:
    """Describe how ``new`` loosens ``old``, or return None."""
    if new is None:
        return "was removed"
    if new is UNPARSEABLE:
        return "is no longer a literal value the check can compare"
    if kind == "max" and isinstance(old, int) and isinstance(new, int) and new > old:
        return f"grew from {old} to {new}"
    if (
        kind == "members"
        and isinstance(old, set | frozenset)
        and isinstance(new, set | frozenset)
    ):
        added = sorted(map(str, new - old))
        return f"gained {added}" if added else None
    if kind == "pairs" and (added := sorted(_pairs(new) - _pairs(old))):
        return f"gained {added}"
    if kind == "kept-pairs" and (lost := sorted(_pairs(old) - _pairs(new))):
        return f"lost {lost}"
    if kind == "sum" and isinstance(old, dict) and isinstance(new, dict):
        before, after = sum(old.values()), sum(new.values())
        return f"total grew from {before} to {after}" if after > before else None
    return None


def check_ratchets(diff: Diff) -> Iterator[Finding]:
    rule = "specs/architecture.md#enforced-boundaries-and-gates"
    if BOUNDARIES in diff.changed:
        old_text = diff.read(diff.base, BOUNDARIES)
        new_text = diff.read(diff.head, BOUNDARIES)
        for name, kind in RATCHETS.items():
            old = module_constant(old_text, name)
            if old is None or old is UNPARSEABLE:
                continue  # A ratchet added by this diff has no baseline yet.
            growth = _ratchet_growth(kind, old, module_constant(new_text, name))
            if growth:
                yield Finding(
                    "ratchet",
                    _fix(
                        f"{BOUNDARIES}: {name} {growth}. Ratchets only tighten.",
                        "change the code to satisfy the gate. For size limits, "
                        "split the module by responsibility",
                        rule,
                        OVERRIDE_LABEL,
                    ),
                    OVERRIDE_LABEL,
                )
    if "pyproject.toml" in diff.changed:
        added = sorted(
            set(_ruff_ignores(diff.read(diff.head, "pyproject.toml")))
            - set(_ruff_ignores(diff.read(diff.base, "pyproject.toml")))
        )
        if added:
            yield Finding(
                "ratchet",
                _fix(
                    f"pyproject.toml adds global Ruff ignores {added}.",
                    "fix the code that the rule reports, or add a narrow '# noqa: "
                    "<rule>' comment with a reason on that line",
                    rule,
                    OVERRIDE_LABEL,
                ),
                OVERRIDE_LABEL,
            )


def _ruff_ignores(text: str) -> list[str]:
    try:
        data = tomllib.loads(text) if text else {}
    except tomllib.TOMLDecodeError:
        return []
    return data.get("tool", {}).get("ruff", {}).get("lint", {}).get("ignore", [])


def cli_registrations(text: str) -> int:
    """Count Typer command, sub-app, and lazy command registrations."""
    try:
        tree = ast.parse(text) if text else None
    except SyntaxError:
        return 0
    count = 0
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                target = deco.func if isinstance(deco, ast.Call) else deco
                count += isinstance(target, ast.Attribute) and target.attr == "command"
        elif isinstance(node, ast.Call):
            name = _dotted(node.func).rpartition(".")[2]
            count += name in {"add_typer", "LazyCommandSpec"}
    return count


def check_interfaces(diff: Diff) -> Iterator[Finding]:
    rule = "AGENTS.md (Development rules)"
    fix = (
        "prefer decisions NIKA can make itself or existing CLI flags. Apply label "
        f"'{INTERFACE_LABEL}' if a maintainer approved the new public interface"
    )
    grown = []
    for change in diff.changes:
        if not any(
            p.startswith("src/nika/cli/") and p.endswith(".py") for p in change.paths
        ):
            continue
        old_text, new_text = diff.texts(change)
        delta = cli_registrations(new_text) - cli_registrations(old_text)
        if delta:
            grown.append((change.new or change.old or "", delta))
    if sum(delta for _, delta in grown) > 0:
        files = ", ".join(f"{path} ({delta:+d})" for path, delta in grown)
        yield Finding(
            "interface",
            _fix(f"The diff adds CLI commands or sub-apps: {files}.", fix, rule),
            INTERFACE_LABEL,
        )
    names: set[str] = set()
    for change in diff.changes:
        path = change.new
        if path and path.startswith("src/nika/") and path.endswith(".py"):
            for _, text in diff.hunks(path)[1]:
                names.update(ENV_NAME.findall(text))
    if names:
        known = set(ENV_NAME.findall(_grep_base(diff, "src/nika")))
        if new := sorted(names - known):
            yield Finding(
                "interface",
                _fix(f"The diff adds environment variable names {new}.", fix, rule),
                INTERFACE_LABEL,
            )


def _grep_base(diff: Diff, prefix: str) -> str:
    try:
        return diff.git(
            "grep", "-h", "-o", "-E", ENV_NAME.pattern, diff.base, "--", prefix
        )
    except subprocess.CalledProcessError:
        return ""  # git grep exits 1 when nothing matches.


def _scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> dict[str, str | list[str]]:
    """Parse the flat YAML frontmatter that specs use: scalars and string lists."""
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    data: dict[str, str | list[str]] = {}
    key = ""
    for raw in text[4:end].splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        current = data.get(key)
        if line.startswith("- ") and isinstance(current, list):
            current.append(_scalar(line[2:]))
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if value.startswith("[") and value.endswith("]"):
            data[key] = [_scalar(v) for v in value[1:-1].split(",") if v.strip()]
        else:
            data[key] = _scalar(value) if value else []
    return data


def glob_match(path: str, pattern: str) -> bool:
    """Match a repository path against a glob where ``**`` spans directories."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    regex = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            regex, i = regex + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            regex, i = regex + ".*", i + 2
        elif pattern[i] == "*":
            regex, i = regex + "[^/]*", i + 1
        elif pattern[i] == "?":
            regex, i = regex + "[^/]", i + 1
        else:
            regex, i = regex + re.escape(pattern[i]), i + 1
    return re.fullmatch(regex, path) is not None


def _as_list(value: str | list[str] | None) -> list[str]:
    if isinstance(value, list):
        return value
    return [value] if value else []


def check_spec_scope(diff: Diff, pr_body: str, strict: bool) -> Iterator[Finding]:
    evidence = f"{pr_body}\n{diff.commit_messages()}"
    for spec in diff.tree(diff.head, "specs"):
        if not spec.endswith(".md"):
            continue
        meta = parse_frontmatter(diff.read(diff.head, spec))
        scope, tests = _as_list(meta.get("scope")), _as_list(meta.get("tests"))
        touched = sorted(
            path
            for path in diff.changed - {spec}
            if any(glob_match(path, pattern) for pattern in scope)
        )
        if not touched or spec in diff.changed:
            continue
        if any(glob_match(path, t) for path in diff.changed for t in tests):
            continue
        # A "Preserved:" note must name this spec by path or file stem.
        stem = spec.rsplit("/", 1)[-1].removesuffix(".md")
        named = {
            item.split("#", 1)[0].rsplit("/", 1)[-1].removesuffix(".md")
            for item in re.findall(r"Preserved:\s*([^\s,;]+)", evidence)
        }
        if spec in evidence or stem in named:
            continue
        shown = ", ".join(touched[:5]) + (" ..." if len(touched) > 5 else "")
        yield Finding(
            "spec-scope",
            _fix(
                f"The diff changes {shown}, which {spec} covers, but changes neither "
                "the spec nor its tests.",
                f"update {spec} or its tests, or add 'Preserved: {spec}#<section>' "
                "to the PR body to state that the contract still holds",
                "specs/README.md#change-a-contract",
            ),
            None,
            blocking=strict,
        )


CHECKS: tuple[Callable[[Diff], Iterable[Finding]], ...] = (
    check_test_weakening,
    check_protected,
    check_ratchets,
    check_interfaces,
)


def evaluate(
    diff: Diff, labels: set[str], pr_body: str = "", strict: bool = False
) -> tuple[list[Finding], list[Finding]]:
    """Return (errors, notices). A finding whose label is present becomes a notice."""
    errors, notices = [], []
    findings = [f for check in CHECKS for f in check(diff)]
    findings += check_spec_scope(diff, pr_body, strict)
    for finding in findings:
        overridden = finding.label is not None and finding.label in labels
        (errors if finding.blocking and not overridden else notices).append(finding)
    return errors, notices


def _emit(level: str, finding: Finding) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        body = finding.message.replace("%", "%25").replace("\n", "%0A")
        print(f"::{level} title=PR guardrail ({finding.check})::{body}")
    else:
        print(f"{level.upper()} [{finding.check}] {finding.message}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="Base revision of the PR.")
    parser.add_argument("--head", required=True, help="Head revision of the PR.")
    parser.add_argument("--labels", default="", help="Comma-separated PR labels.")
    parser.add_argument("--pr-body", default="", help="PR body text or a file with it.")
    parser.add_argument(
        "--strict-spec-scope",
        action="store_true",
        help="Fail, instead of warn, when code in a spec scope changes alone.",
    )
    args = parser.parse_args(argv)
    labels = {label.strip() for label in args.labels.split(",") if label.strip()}
    body = args.pr_body
    if body and os.path.isfile(body):
        with open(body, encoding="utf-8") as handle:
            body = handle.read()
    errors, notices = evaluate(
        Diff(args.base, args.head), labels, body, args.strict_spec_scope
    )
    for finding in notices:
        _emit("warning", finding)
    for finding in errors:
        _emit("error", finding)
    print(f"PR guardrails: {len(errors)} error(s), {len(notices)} notice(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
