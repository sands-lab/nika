"""Checks of .github/scripts/check_pr_guardrails.py against synthetic git diffs."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[2] / ".github/scripts/check_pr_guardrails.py"
_SPEC = importlib.util.spec_from_file_location("check_pr_guardrails", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
sys.modules["check_pr_guardrails"] = guard
_SPEC.loader.exec_module(guard)

TEST = guard.TEST_LABEL
RELEASE = guard.RELEASE_LABEL
INTERFACE = guard.INTERFACE_LABEL
OVERRIDE = guard.OVERRIDE_LABEL


class Repo:
    """A throwaway Git repository with one commit per call to ``commit``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({"README.md": "base\n"})

    def git(self, *args: str) -> str:
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=guardrail-test",
                "-c",
                "user.email=guardrail@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def commit(
        self, files: dict[str, str | None], message: str = "test: change"
    ) -> str:
        for path, text in files.items():
            target = self.root / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def check(self, base: str, head: str, labels=(), body="", strict=False):
        diff = guard.Diff(base, head, cwd=str(self.root))
        return guard.evaluate(diff, set(labels), body, strict)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _checks(findings) -> list[str]:
    return [finding.check for finding in findings]


TEST_FILE = "import pytest\n\n\ndef test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n"


@pytest.mark.parametrize(
    "line",
    [
        "pytest.skip('slow')",
        "pytest.xfail('flaky')",
        "pytest.importorskip('docker')",
    ],
)
def test_new_skip_calls_fail_without_label(repo: Repo, line: str) -> None:
    base = repo.commit({"tests/test_x.py": TEST_FILE})
    head = repo.commit(
        {"tests/test_x.py": TEST_FILE.replace("assert True\n\n\n", f"{line}\n\n\n", 1)}
    )
    errors, _ = repo.check(base, head)
    assert _checks(errors) == ["test-weakening"]
    assert "Fix:" in errors[0].message and "Rule: AGENTS.md" in errors[0].message
    errors, notices = repo.check(base, head, labels=[TEST])
    assert not errors and _checks(notices) == ["test-weakening"]


@pytest.mark.parametrize(
    "decorator",
    [
        "@pytest.mark.skip",
        "@pytest.mark.skipif(True, reason='x')",
        "@pytest.mark.xfail",
    ],
)
def test_new_skip_markers_fail(repo: Repo, decorator: str) -> None:
    base = repo.commit({"tests/test_x.py": TEST_FILE})
    head = repo.commit(
        {"tests/test_x.py": TEST_FILE.replace("def test_b", f"{decorator}\ndef test_b")}
    )
    assert _checks(repo.check(base, head)[0]) == ["test-weakening"]


def test_skip_words_in_strings_and_comments_pass(repo: Repo) -> None:
    base = repo.commit({"tests/test_x.py": TEST_FILE})
    head = repo.commit(
        {"tests/test_x.py": TEST_FILE + "# pytest.skip here\nTEXT = 'pytest.xfail'\n"}
    )
    assert repo.check(base, head) == ([], [])


def test_moved_and_renamed_tests_pass(repo: Repo) -> None:
    skipped = TEST_FILE.replace("assert True\n\n\n", "pytest.skip('x')\n\n\n", 1)
    base = repo.commit({"tests/test_x.py": skipped, "tests/test_y.py": "X = 1\n"})
    (repo.root / "tests/unit").mkdir()
    repo.git("mv", "tests/test_x.py", "tests/unit/test_x.py")
    renamed = repo.commit({})
    assert repo.check(base, renamed) == ([], [])
    moved = repo.commit(
        {
            "tests/unit/test_x.py": "import pytest\n\n\ndef test_a():\n    pytest.skip('x')\n",
            "tests/test_y.py": "def test_b():\n    assert True\n",
        }
    )
    assert repo.check(base, moved) == ([], [])


def test_net_test_deletion_fails(repo: Repo) -> None:
    base = repo.commit({"tests/test_x.py": TEST_FILE})
    head = repo.commit({"tests/test_x.py": TEST_FILE.split("\n\n\ndef test_b")[0]})
    errors, _ = repo.check(base, head)
    assert _checks(errors) == ["test-weakening"] and "test_b" in errors[0].message
    deleted = repo.commit({"tests/test_x.py": None})
    assert "test_a, test_b" in repo.check(base, deleted)[0][0].message
    renamed = repo.commit({"tests/test_x.py": TEST_FILE.replace("test_b", "test_c")})
    assert repo.check(base, renamed) == ([], [])


RELEASE_YAML = "id: nika-bench\nversion: 0.1.0\nengine:\n  tag: aaa\n  api:\n    version: 1\ndefaults:\n  n_trials: 3\n"


def test_published_release_edits_need_guardrail_override(repo: Repo) -> None:
    base = repo.commit({"benchmark/releases/0.1.0/test.yaml": "- a\n"})
    head = repo.commit({"benchmark/releases/0.1.0/test.yaml": "- b\n"})
    errors, _ = repo.check(base, head)
    assert [f.label for f in errors] == [OVERRIDE]
    assert "Published releases do not change" in errors[0].message
    assert repo.check(base, head, labels=[RELEASE])[0]
    assert not repo.check(base, head, labels=[OVERRIDE])[0]


def test_new_release_and_engine_retag_need_release_label(repo: Repo) -> None:
    base = repo.commit({"benchmark/releases/0.1.0/RELEASE.yaml": RELEASE_YAML})
    added = repo.commit({"benchmark/releases/0.3.0/RELEASE.yaml": RELEASE_YAML})
    assert [f.label for f in repo.check(base, added)[0]] == [RELEASE]
    assert not repo.check(base, added, labels=[RELEASE])[0]
    retag = repo.commit(
        {
            "benchmark/releases/0.1.0/RELEASE.yaml": RELEASE_YAML.replace(
                "tag: aaa", "tag: bbb"
            )
        }
    )
    assert not repo.check(added, retag, labels=[RELEASE])[0]
    other = repo.commit(
        {
            "benchmark/releases/0.1.0/RELEASE.yaml": RELEASE_YAML.replace(
                "tag: bbb", "tag: ccc"
            ).replace("n_trials: 3", "n_trials: 5")
        }
    )
    assert [f.label for f in repo.check(retag, other, labels=[RELEASE])[0]] == [
        OVERRIDE
    ]


def test_release_moves_are_release_changes(repo: Repo) -> None:
    base = repo.commit({"benchmark/releases/0.1.0/test.yaml": "- a\n"})
    repo.git("mv", "benchmark/releases/0.1.0", "benchmark/releases/0.3.0")
    moved = repo.commit({})
    # The move removes a published file and adds a new release.
    assert sorted(f.label for f in repo.check(base, moved)[0]) == [OVERRIDE, RELEASE]
    repo.git("mv", "benchmark/releases/0.3.0", "benchmark/archive")
    out = repo.commit({})
    assert [f.label for f in repo.check(moved, out)[0]] == [OVERRIDE]
    staging = repo.commit({"benchmark/working/test.yaml": "- b\n"})
    added = repo.commit(
        {
            "benchmark/working/test.yaml": None,
            "benchmark/releases/0.4.0/test.yaml": "- b\n",
        }
    )
    assert [f.label for f in repo.check(staging, added)[0]] == [RELEASE]


def test_engine_fixture_edits_need_release_label(repo: Repo) -> None:
    base = repo.commit({"tests/fixtures/benchmark/engines/abc/a.json": "{}\n"})
    head = repo.commit({"tests/fixtures/benchmark/engines/abc/a.json": "[]\n"})
    assert [f.label for f in repo.check(base, head)[0]] == [RELEASE]
    assert not repo.check(base, head, labels=[RELEASE])[0]


def test_generated_specs_need_a_generator_change(repo: Repo) -> None:
    base = repo.commit({"specs/generated/coverage-matrix.md": "| a |\n"})
    hand = repo.commit({"specs/generated/coverage-matrix.md": "| b |\n"})
    errors, _ = repo.check(base, hand)
    assert _checks(errors) == ["protected-artifacts"]
    assert "--write-docs" in errors[0].message
    regenerated = repo.commit(
        {"specs/generated/coverage-matrix.md": "| c |\n", "src/nika/x.py": "X = 1\n"}
    )
    assert repo.check(hand, regenerated) == ([], [])


BOUNDARIES = """\
MAX_SOURCE_LINES = 1000
KNOWN_UPWARD_IMPORTS: set[tuple[str, str]] = set()
FAILURE_SHARED_PACKAGES = {"rca", "support"}
PACKAGE_FORBIDDEN_IMPORTS: dict[str, set[str]] = {"probes": {"failures", "net_env"}}
REVIEWED_CROSS_DOMAIN_FAILURE_IMPORTS: dict[str, set[str]] = {"a.py": {"m"}}
REVIEWED_DYNAMIC_IMPORTS: dict[str, int] = {"a.py": 1, "b.py": 2}
HOST_PATH_BASELINE: dict[str, int] = {"c.py": 2}
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("MAX_SOURCE_LINES = 1000", "MAX_SOURCE_LINES = 1200"),
        ("= set()", '= {("probes", "cli")}'),
        ('{"rca", "support"}', '{"rca", "support", "helpers"}'),
        ('{"failures", "net_env"}', '{"failures"}'),
        ('{"a.py": {"m"}}', '{"a.py": {"m", "n"}}'),
        ('"b.py": 2}', '"b.py": 2, "c.py": 1}'),
        ('{"c.py": 2}', '{"c.py": 3}'),
        ("MAX_SOURCE_LINES = 1000\n", ""),
        ('{"rca", "support"}', "set(SHARED)"),
    ],
)
def test_ratchets_only_tighten(repo: Repo, old: str, new: str) -> None:
    path = guard.BOUNDARIES
    base = repo.commit({path: BOUNDARIES})
    head = repo.commit({path: BOUNDARIES.replace(old, new)})
    errors, _ = repo.check(base, head)
    assert _checks(errors) == ["ratchet"]
    assert not repo.check(base, head, labels=[OVERRIDE])[0]


def test_tightened_or_new_ratchets_pass(repo: Repo) -> None:
    path = guard.BOUNDARIES
    base = repo.commit({path: BOUNDARIES.replace("HOST_PATH_BASELINE", "OTHER")})
    tighter = (
        BOUNDARIES.replace("1000", "900")
        .replace('"b.py": 2', '"b.py": 1')
        .replace('{"a.py": {"m"}}', "{}")
    )
    head = repo.commit({path: tighter})
    assert repo.check(base, head) == ([], [])


def test_new_global_ruff_ignores_fail(repo: Repo) -> None:
    toml = '[tool.ruff.lint]\nselect = ["E"]\nignore = ["B027"]\n'
    base = repo.commit({"pyproject.toml": toml})
    head = repo.commit({"pyproject.toml": toml.replace('"B027"', '"B027", "E501"')})
    errors, _ = repo.check(base, head)
    assert _checks(errors) == ["ratchet"] and "E501" in errors[0].message
    fewer = repo.commit({"pyproject.toml": toml.replace('"B027"', "")})
    assert repo.check(head, fewer) == ([], [])


CLI = "import typer\napp = typer.Typer()\n\n\n@app.command()\ndef one():\n    pass\n"


@pytest.mark.parametrize(
    "extra",
    [
        "\n\n@app.command('two')\ndef two():\n    pass\n",
        "\napp.add_typer(typer.Typer(), name='sub')\n",
        "\nSPEC = LazyCommandSpec('m', 'a', 'help')\n",
    ],
)
def test_new_cli_registrations_need_interface_label(repo: Repo, extra: str) -> None:
    base = repo.commit({"src/nika/cli/commands/x.py": CLI})
    head = repo.commit({"src/nika/cli/commands/x.py": CLI + extra})
    errors, _ = repo.check(base, head)
    assert [f.label for f in errors] == [INTERFACE]
    assert not repo.check(base, head, labels=[INTERFACE])[0]


def test_moved_cli_command_passes(repo: Repo) -> None:
    base = repo.commit({"src/nika/cli/commands/x.py": CLI})
    head = repo.commit(
        {"src/nika/cli/commands/x.py": None, "src/nika/cli/commands/y.py": CLI}
    )
    assert repo.check(base, head) == ([], [])


def test_new_env_var_names_need_interface_label(repo: Repo) -> None:
    base = repo.commit(
        {"src/nika/config.py": "import os\nA = os.getenv('NIKA_STATE_DIR')\n"}
    )
    reused = repo.commit(
        {"src/nika/other.py": "import os\nB = os.environ['NIKA_STATE_DIR']\n"}
    )
    assert repo.check(base, reused) == ([], [])
    added = repo.commit(
        {"src/nika/other.py": "import os\nB = os.getenv('NIKA_NEW_KNOB')\n"}
    )
    errors, _ = repo.check(base, added)
    assert [f.label for f in errors] == [INTERFACE] and "NIKA_NEW_KNOB" in errors[
        0
    ].message


SPEC = "---\nscope: [src/nika/engine/**, src/nika/one.py]\ntests:\n  - tests/test_engine.py\nstatus: implemented\n---\n# Spec\n"


def test_spec_scope_changes_warn_or_fail(repo: Repo) -> None:
    base = repo.commit(
        {"specs/contracts/engine.md": SPEC, "src/nika/engine/a.py": "A = 1\n"}
    )
    head = repo.commit({"src/nika/engine/a.py": "A = 2\n"})
    errors, notices = repo.check(base, head)
    assert not errors and _checks(notices) == ["spec-scope"]
    assert "specs/contracts/engine.md" in notices[0].message
    assert _checks(repo.check(base, head, strict=True)[0]) == ["spec-scope"]
    body = "Preserved: specs/contracts/engine.md#scoring"
    assert repo.check(base, head, body=body, strict=True) == ([], [])
    assert repo.check(base, head, body="Preserved: engine", strict=True) == ([], [])
    # A note that names another spec does not cover this one.
    other = "Preserved: specs/contracts/other.md#x"
    assert _checks(repo.check(base, head, body=other, strict=True)[0]) == ["spec-scope"]


CODE_CHANGE = {"src/nika/engine/a.py": "A = 2\n"}


@pytest.mark.parametrize(
    "files",
    [
        {**CODE_CHANGE, "tests/test_engine.py": "def test_e():\n    assert True\n"},
        {**CODE_CHANGE, "specs/contracts/engine.md": SPEC + "More.\n"},
        {"src/nika/elsewhere.py": "B = 1\n"},
    ],
)
def test_spec_scope_accepts_spec_or_test_evidence(repo: Repo, files) -> None:
    base = repo.commit(
        {"specs/contracts/engine.md": SPEC, "src/nika/engine/a.py": "A = 1\n"}
    )
    head = repo.commit(files)
    assert repo.check(base, head, strict=True) == ([], [])


def test_spec_scope_reads_commit_messages(repo: Repo) -> None:
    base = repo.commit(
        {"specs/contracts/engine.md": SPEC, "src/nika/one.py": "A = 1\n"}
    )
    head = repo.commit(
        {"src/nika/one.py": "A = 2\n"},
        "refactor(engine): rename\n\nPreserved: specs/contracts/engine.md#identity",
    )
    assert repo.check(base, head, strict=True) == ([], [])


def test_parse_frontmatter_reads_flow_and_block_lists() -> None:
    assert guard.parse_frontmatter(SPEC) == {
        "scope": ["src/nika/engine/**", "src/nika/one.py"],
        "tests": ["tests/test_engine.py"],
        "status": "implemented",
    }
    quoted = "---\nscope: ['a/*', \"b\"]\nstatus: 'draft'\n---\n"
    assert guard.parse_frontmatter(quoted) == {"scope": ["a/*", "b"], "status": "draft"}
    assert guard.parse_frontmatter("# No frontmatter\n") == {}
    assert guard.parse_frontmatter("---\nscope: [a]\n") == {}


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("src/nika/a/b/c.py", "src/nika/a/**", True),
        ("src/nika/a.py", "src/nika/*.py", True),
        ("src/nika/a/b.py", "src/nika/*.py", False),
        ("src/nika/x/test.py", "src/**/test.py", True),
        ("src/test.py", "src/**/test.py", True),
        ("src/nika/engine_protocol.py", "src/nika/engine_protocol.py", True),
        ("src/nika/engine/x.py", "src/nika/engine/", True),
        ("src/nika/engines.py", "src/nika/engine/", False),
    ],
)
def test_glob_match(path: str, pattern: str, expected: bool) -> None:
    assert guard.glob_match(path, pattern) is expected


def test_module_constant_and_fact_helpers() -> None:
    assert guard.module_constant(BOUNDARIES, "KNOWN_UPWARD_IMPORTS") == set()
    assert guard.module_constant(BOUNDARIES, "HOST_PATH_BASELINE") == {"c.py": 2}
    assert guard.module_constant(BOUNDARIES, "MISSING") is None
    assert guard.module_constant("X = (", "X") is None
    assert guard.module_constant('X = set(["a"])', "X") == {"a"}
    assert guard.module_constant("X = set(names)", "X") is guard.UNPARSEABLE
    assert guard.cli_registrations(CLI) == 1
    assert guard.cli_registrations("@app.command\ndef f():\n    pass\n") == 1
    weak, tests = guard.python_facts(
        TEST_FILE + "@pytest.mark.skip\ndef test_c(): ...\n"
    )
    assert weak == {"pytest.mark.skip": 1}
    assert tests == {"test_a": 1, "test_b": 1, "test_c": 1}


def test_main_reports_errors_and_reads_body_file(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    base = repo.commit({"tests/test_x.py": TEST_FILE})
    head = repo.commit({"tests/test_x.py": None})
    monkeypatch.chdir(repo.root)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert guard.main(["--base", base, "--head", head]) == 1
    out = capsys.readouterr().out
    assert "ERROR [test-weakening]" in out and "1 error(s)" in out
    body = tmp_path / "body.md"
    body.write_text("Test changes: removed obsolete tests.\n", encoding="utf-8")
    argv = ["--base", base, "--head", head, "--labels", f" {TEST} ,x"]
    assert guard.main([*argv, "--pr-body", str(body)]) == 0
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert guard.main(["--base", base, "--head", head]) == 1
    assert "::error title=PR guardrail (test-weakening)::" in capsys.readouterr().out
