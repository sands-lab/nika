"""Links, paths, commands, and agent instructions match the repository."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path
from urllib.parse import unquote

import pytest

pytestmark = pytest.mark.contract

REPO = Path(__file__).resolve().parents[2]
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".nika_cache", "results"}
LINK_DIRS = ("specs", "docs", ".agents/skills", ".claude")
ROOT_BUDGET, SCOPED_BUDGET, CHAIN_BUDGET = (8_192, 4_096, 24_576)
DUPLICATE_MIN = 60
FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE = re.compile(r"`[^`\n]*`")
LINK = re.compile(
    r"\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
)
REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)>?", re.M)
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
HTML_ID = re.compile(r"<[a-zA-Z][^>]*?\s(?:id|name)=[\"']([^\"']+)[\"']")
REPO_PATH = re.compile(r"`((?:src|tests|scripts|specs|docs|\.github)/[^`\s]*)`")
NIKA_CALL = re.compile(r"uv run nika((?:[ \t]+[a-z][a-z0-9_-]*)*)")
RULE_REF = re.compile(r"\b((?:specs|docs)/[\w./-]+\.md|[A-Z]+\.md)(?:#([\w-]+))?")
GATE_FILES = (
    "tests/ci/test_authoring_boundaries.py",
    "tests/conftest.py",
    ".github/scripts/check_pr_guardrails.py",
    "scripts/git-hooks/commit-msg",
)


def _gate(violations: Iterable[str], fix: str, rule: str) -> str:
    return "\n".join([*sorted(violations), f"Fix: {fix}.", f"Rule: {rule}."])


def walk(root: Path, name: str = "*.md", dirs: Iterable[str] = ("",)) -> list[Path]:
    """Files under ``dirs`` that match ``name``, without following symlinks."""
    found: set[Path] = set()
    for rel in dirs:
        base = root / rel
        if not base.is_dir() or base.is_symlink():
            continue
        for current, subdirs, files in os.walk(base):
            subdirs[:] = [
                d
                for d in subdirs
                if d not in SKIP_DIRS and not (Path(current) / d).is_symlink()
            ]
            found.update(Path(current) / f for f in files if Path(f).match(name))
    return sorted(found)


def markdown_files(root: Path) -> list[Path]:
    return sorted({*root.glob("*.md"), *walk(root, dirs=LINK_DIRS)})


def prose_lines(text: str) -> Iterator[str]:
    """Lines outside fenced code blocks, with inline code removed."""
    fenced = False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            yield line


def slugify(heading: str) -> str:
    """GitHub heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(text: str) -> set[str]:
    found: set[str] = set(HTML_ID.findall(text))
    counts: dict[str, int] = {}
    for line in prose_lines(text):
        if match := HEADING.match(line):
            slug = slugify(match.group(1))
            found.add(f"{slug}-{counts[slug]}" if slug in counts else slug)
            counts[slug] = counts.get(slug, 0) + 1
    return found


def link_targets(text: str) -> Iterator[str]:
    body = "\n".join(INLINE_CODE.sub("", line) for line in prose_lines(text))
    yield from LINK.findall(body)
    yield from REF_LINK.findall(body)


def tracked_at_head(root: Path, path: Path) -> bool:
    """Whether ``path`` is committed at HEAD, for checkouts that omit a tracked file."""
    if not (root / ".git").exists():
        return False
    try:
        relative = path.relative_to(root.resolve()).as_posix()
    except ValueError:
        return False
    # ls-tree reads only trees, so it works where the file's blob is absent.
    found = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", "HEAD", "--", relative],
        capture_output=True,
        text=True,
        check=False,
    )
    return found.returncode == 0 and found.stdout.strip() == relative


def broken_links(root: Path, files: Iterable[Path]) -> list[str]:
    broken, cache = [], {}
    for path in files:
        text = path.read_text(encoding="utf-8")
        for target in link_targets(text):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue  # http:, https:, mailto:, and other schemes.
            file_part, _, anchor = unquote(target).partition("#")
            base = root if file_part.startswith("/") else path.parent
            resolved = (base / file_part.lstrip("/")).resolve() if file_part else path
            where = f"{path.relative_to(root)} links to {target}"
            if not resolved.exists():
                if not tracked_at_head(root, resolved):
                    broken.append(f"{where}: missing file")
            elif anchor and resolved.suffix == ".md" and resolved.is_file():
                if resolved not in cache:
                    cache[resolved] = anchors(resolved.read_text(encoding="utf-8"))
                if anchor not in cache[resolved]:
                    broken.append(f"{where}: missing anchor")
    return broken


def instruction_files(root: Path) -> list[Path]:
    """Agent instructions and contracts whose code references must resolve."""
    specs = [
        p
        for p in walk(root, dirs=("specs",))
        if p.relative_to(root).parts[1] != "proposals"
    ]
    return sorted(
        {*walk(root, "AGENTS.md"), *specs, *walk(root, "SKILL.md", (".agents/skills",))}
    )


def missing_repo_paths(root: Path, files: Iterable[Path]) -> list[str]:
    missing = []
    for path in files:
        for ref in REPO_PATH.findall("\n".join(prose_lines(path.read_text("utf-8")))):
            if any(mark in ref for mark in ("<", "{", "...", "$")):
                continue  # Template placeholders.
            clean = re.split(r"::|#|:(?=\d)", ref)[0].rstrip(".,;:)")
            if "*" in clean:
                exists = any(root.glob(clean))
            else:
                exists = (root / clean).exists()
            if not exists:
                missing.append(f"{path.relative_to(root)} names missing path {ref}")
    return missing


def unknown_nika_commands(texts: dict[str, str], resolve) -> list[str]:
    """``uv run nika`` calls whose words do not name a CLI command."""
    unknown = []
    for name, text in texts.items():
        for words in NIKA_CALL.findall(text):
            if words.split() and (bad := resolve(words.split())):
                unknown.append(f"{name}: uv run nika{words} ({bad})")
    return unknown


def click_resolver():
    """Return resolve(words) -> problem text or None, backed by the real CLI."""
    import click
    import typer

    from nika.cli.main import app

    root = typer.main.get_command(app)

    def resolve(words: list[str]) -> str | None:
        command = root
        for word in words:
            if not isinstance(command, click.Group):
                return None  # The rest are arguments of a leaf command.
            child = command.get_command(click.Context(command), word)
            if child is None:
                return f"no command {word!r}"
            command = child
        return None

    return resolve


def agents_problems(root: Path) -> list[str]:
    """Budgets and pointers for the root and scoped AGENTS.md files."""
    top = root / "AGENTS.md"
    scoped = [p for p in walk(root, "AGENTS.md") if p != top]
    problems = []
    if (size := len(top.read_bytes())) > ROOT_BUDGET:
        problems.append(f"AGENTS.md has {size} bytes, budget {ROOT_BUDGET}")
    top_sentences = sentences(top.read_text(encoding="utf-8"))
    for path in scoped:
        rel = path.relative_to(root)
        if (size := len(path.read_bytes())) > SCOPED_BUDGET:
            problems.append(f"{rel} has {size} bytes, budget {SCOPED_BUDGET}")
        pointer = path.with_name("CLAUDE.md")
        if (
            not pointer.is_file()
            or pointer.read_text(encoding="utf-8") != "@AGENTS.md\n"
        ):
            problems.append(f"{pointer.relative_to(root)} is not '@AGENTS.md'")
        dirs = [d for d in path.parents if d == root or root in d.parents]
        total = sum(
            len((d / "AGENTS.md").read_bytes())
            for d in dirs
            if (d / "AGENTS.md").is_file()
        )
        if total >= CHAIN_BUDGET:
            problems.append(f"{rel} loads a {total}-byte AGENTS.md chain")
        for sentence in sorted(top_sentences & sentences(path.read_text("utf-8"))):
            problems.append(f"{rel} repeats root sentence: {sentence[:80]}")
    return problems


def sentences(text: str) -> set[str]:
    """Normalized prose sentences longer than the duplicate threshold.

    Blank lines, headings, list items, and table rows start a new block, so a
    heading never merges into the sentence after it.
    """
    blocks: list[list[str]] = [[]]
    for line in prose_lines(text):
        if not line.strip() or re.match(r"^\s*(#|[-*+] |\d+\. |\|)", line):
            blocks.append([])
        blocks[-1].append(re.sub(r"^\s*(#+|[-*+]|\d+\.)\s+", "", line).strip())
    found = set()
    for block in blocks:
        prose = re.sub(r"\s+", " ", " ".join(block)).strip()
        found.update(
            p for p in re.split(r"(?<=[.!?])\s+", prose) if len(p) > DUPLICATE_MIN
        )
    return found


def table_rows(text: str) -> set[str]:
    return {
        re.sub(r"\s+", " ", line.strip())
        for line in prose_lines(text)
        if line.lstrip().startswith("|")
        and not re.match(r"^\s*\|[\s|:-]+\|\s*$", line)
        and len(line.strip()) > DUPLICATE_MIN
    }


def duplicated_rows(root: Path) -> list[str]:
    docs: dict[str, str] = {}
    for path in walk(root, dirs=("docs",)):
        for row in table_rows(path.read_text(encoding="utf-8")):
            docs.setdefault(row, path.relative_to(root).as_posix())
    duplicated = []
    for path in walk(root, dirs=("specs",)):
        for row in sorted(table_rows(path.read_text(encoding="utf-8"))):
            if row in docs:
                duplicated.append(
                    f"{path.relative_to(root)} and {docs[row]}: {row[:80]}"
                )
    return duplicated


def broken_rule_refs(root: Path, files: Iterable[str]) -> list[str]:
    """``Rule:`` and doc references in gate messages that do not resolve."""
    broken = []
    for rel in files:
        for doc, anchor in RULE_REF.findall((root / rel).read_text(encoding="utf-8")):
            target = root / doc
            if not target.is_file():
                broken.append(f"{rel} cites missing {doc}")
            elif anchor and anchor not in anchors(target.read_text(encoding="utf-8")):
                broken.append(f"{rel} cites missing anchor {doc}#{anchor}")
    return broken


# Repository checks.


def test_markdown_links_and_anchors_resolve() -> None:
    problems = broken_links(REPO, markdown_files(REPO))
    assert not problems, _gate(
        problems,
        "point the link at an existing file and a heading that exists there, or add "
        '<a id="..."></a> at the target',
        "AGENTS.md",
    )


def test_backticked_repo_paths_exist() -> None:
    problems = missing_repo_paths(REPO, instruction_files(REPO))
    assert not problems, _gate(
        problems,
        "update the path to the current file, or remove the stale reference",
        "AGENTS.md",
    )


def test_uv_run_nika_calls_name_real_commands() -> None:
    # Commands usually sit in fenced shell blocks, so read the whole file.
    texts = {
        p.relative_to(REPO).as_posix(): p.read_text("utf-8")
        for p in instruction_files(REPO)
    }
    problems = unknown_nika_commands(texts, click_resolver())
    assert not problems, _gate(
        problems,
        "use a command that 'uv run nika --help' lists, or update the text after a "
        "CLI rename",
        "docs/operations/cli-reference.md",
    )


def test_agents_md_budgets_pointers_and_chain() -> None:
    problems = agents_problems(REPO)
    assert not problems, _gate(
        problems,
        "keep root AGENTS.md rules that hold on every task, move subtree rules to a "
        "scoped AGENTS.md with a CLAUDE.md that contains '@AGENTS.md', and state "
        "each rule in one file only",
        "AGENTS.md",
    )


def test_cli_reference_lists_every_top_level_command() -> None:
    from nika.cli.main import LAZY_COMMANDS

    text = (REPO / "docs/operations/cli-reference.md").read_text(encoding="utf-8")
    section = text.partition("## Command tree")[2].partition("\n## ")[0]
    listed = set(re.findall(r"^\| `nika ([a-z-]+)` \|", section, re.M))
    drift = sorted(listed ^ LAZY_COMMANDS.keys())
    assert not drift, _gate(
        [f"Command tree and LAZY_COMMANDS differ by {drift}"],
        "add or remove the row in the Command tree table of "
        "docs/operations/cli-reference.md",
        "docs/operations/cli-reference.md#command-tree",
    )


def test_mcp_reference_lists_every_registered_server() -> None:
    from nika.mcp.registry import MCP_SERVER_SPECS

    text = (REPO / "docs/agents/mcp-servers.md").read_text(encoding="utf-8")
    missing = [
        f"`{name}` is not documented"
        for name in MCP_SERVER_SPECS
        if f"`{name}`" not in text
    ]
    assert not missing, _gate(
        missing,
        "describe each server in MCP_SERVER_SPECS in docs/agents/mcp-servers.md",
        "docs/agents/mcp-servers.md",
    )


def test_docs_and_specs_do_not_copy_table_rows() -> None:
    problems = duplicated_rows(REPO)
    assert not problems, _gate(
        problems,
        "keep the row in one place and link to it from the other",
        "specs/README.md#where-a-rule-belongs",
    )


def test_gate_messages_cite_existing_rules() -> None:
    problems = broken_rule_refs(REPO, GATE_FILES)
    assert not problems, _gate(
        problems,
        "cite a spec file and heading anchor that exist in the repository",
        "specs/README.md",
    )


# Synthetic checks: each checker passes and fails on purpose.


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def test_slugify_and_anchors_follow_github() -> None:
    assert slugify("Public Python API stability, versioning, and policy") == (
        "public-python-api-stability-versioning-and-policy"
    )
    assert slugify("`nika session`") == "nika-session"
    assert slugify("[Link](x.md) & more") == "link--more"
    text = '# Title\n## Same\n## Same\n```\n# Not a heading\n```\n<a id="custom"></a>\n'
    assert anchors(text) == {"title", "same", "same-1", "custom"}


def test_synthetic_links(tmp_path: Path) -> None:
    root = _write(
        tmp_path,
        {
            "README.md": "[ok](docs/a.md#part-one) [web](https://x.org) [self](#top)\n"
            "[ref]: docs/a.md\n`[code](missing.md)`\n# Top\n",
            "docs/a.md": "## Part one\n[up](../README.md) [py](../src/x.py#L3)\n",
            "src/x.py": "",
        },
    )
    assert broken_links(root, markdown_files(root)) == []
    (root / "docs/b.md").write_text(
        "[gone](missing.md) [anchor](a.md#nope) [abs](/src/y.py)\n", encoding="utf-8"
    )
    assert broken_links(root, markdown_files(root)) == [
        "docs/b.md links to missing.md: missing file",
        "docs/b.md links to a.md#nope: missing anchor",
        "docs/b.md links to /src/y.py: missing file",
    ]


def test_synthetic_repo_paths(tmp_path: Path) -> None:
    root = _write(
        tmp_path,
        {
            "AGENTS.md": "Use `src/a.py:12`, `tests/test_a.py::test_x`, `src/*.py`, "
            "`specs/<name>.md`, and `docs/`.\n```\n`src/gone.py`\n```\n",
            "src/a.py": "",
            "tests/test_a.py": "",
            "docs/x.md": "",
            "specs/proposals/p.md": "`src/draft.py`\n",
            ".agents/skills/s/SKILL.md": "Run `scripts/tool.py`.\n",
        },
    )
    files = instruction_files(root)
    assert [p.relative_to(root).as_posix() for p in files] == [
        ".agents/skills/s/SKILL.md",
        "AGENTS.md",
    ]
    assert missing_repo_paths(root, files) == [
        ".agents/skills/s/SKILL.md names missing path scripts/tool.py"
    ]


def test_synthetic_nika_commands() -> None:
    tree = {"env": {"run": None, "list": None}, "exec": None}

    def resolve(words: list[str]) -> str | None:
        node: dict | None = tree
        for word in words:
            if node is None:
                return None
            if word not in node:
                return f"no command {word!r}"
            node = node[word]
        return None

    texts = {"a.md": "uv run nika env run -s s\nuv run nika exec host ip a\n"}
    assert unknown_nika_commands(texts, resolve) == []
    texts = {"b.md": "uv run nika env deploy\nuv run nika session list\n"}
    assert unknown_nika_commands(texts, resolve) == [
        "b.md: uv run nika env deploy (no command 'deploy')",
        "b.md: uv run nika session list (no command 'session')",
    ]


def test_click_resolver_reads_the_real_cli() -> None:
    resolve = click_resolver()
    assert resolve(["env", "run"]) is None
    assert resolve(["exec", "host", "ip"]) is None
    assert resolve(["no-such-command"]) == "no command 'no-such-command'"


ROOT_AGENTS = "# Rules\n\nAlways keep the default host interface untouched during every lab teardown.\n"


def test_synthetic_agents_chain(tmp_path: Path) -> None:
    root = _write(
        tmp_path,
        {
            "AGENTS.md": ROOT_AGENTS,
            "src/nika/failures/AGENTS.md": "# Failures\n\nModel a failure as a root cause.\n",
            "src/nika/failures/CLAUDE.md": "@AGENTS.md\n",
        },
    )
    assert agents_problems(root) == []
    _write(
        root,
        {
            "AGENTS.md": ROOT_AGENTS + "x" * ROOT_BUDGET,
            "src/nika/failures/AGENTS.md": ROOT_AGENTS + "y" * SCOPED_BUDGET,
            "src/nika/failures/CLAUDE.md": "See AGENTS.md\n",
        },
    )
    problems = agents_problems(root)
    assert (
        problems[0]
        == f"AGENTS.md has {len(ROOT_AGENTS) + ROOT_BUDGET} bytes, budget {ROOT_BUDGET}"
    )
    assert problems[1:3] == [
        f"src/nika/failures/AGENTS.md has {len(ROOT_AGENTS) + SCOPED_BUDGET} bytes, budget {SCOPED_BUDGET}",
        "src/nika/failures/CLAUDE.md is not '@AGENTS.md'",
    ]
    assert problems[3].startswith(
        "src/nika/failures/AGENTS.md repeats root sentence: Always"
    )


def test_synthetic_root_and_chain_budgets(tmp_path: Path) -> None:
    root = _write(tmp_path, {"AGENTS.md": "z" * (ROOT_BUDGET + 1)})
    assert agents_problems(root) == [
        f"AGENTS.md has {ROOT_BUDGET + 1} bytes, budget {ROOT_BUDGET}"
    ]
    big = "w" * (SCOPED_BUDGET - 10)
    files = {"AGENTS.md": "r" * ROOT_BUDGET}
    for depth in range(1, 6):
        files[f"{'/'.join(['d'] * depth)}/AGENTS.md"] = big
        files[f"{'/'.join(['d'] * depth)}/CLAUDE.md"] = "@AGENTS.md\n"
    root = _write(tmp_path / "chain", files)
    total = ROOT_BUDGET + 5 * len(big)
    assert agents_problems(root) == [
        f"d/d/d/d/d/AGENTS.md loads a {total}-byte AGENTS.md chain"
    ]


def test_synthetic_duplicated_rows(tmp_path: Path) -> None:
    row = "| `nika session` | List, inspect, and close active sessions in the lab |\n"
    root = _write(
        tmp_path,
        {"docs/a.md": "| a | b |\n| --- | --- |\n" + row, "specs/b.md": "| x |\n"},
    )
    assert duplicated_rows(root) == []
    (root / "specs/c.md").write_text(row, encoding="utf-8")
    assert duplicated_rows(root) == [f"specs/c.md and docs/a.md: {row.strip()[:80]}"]


def test_synthetic_rule_refs(tmp_path: Path) -> None:
    root = _write(
        tmp_path,
        {
            "specs/arch.md": "# Arch\n## Package layering\n",
            "gate.py": "Rule: specs/arch.md#package-layering. Rule: VERSIONING.md.\n",
        },
    )
    assert broken_rule_refs(root, ["gate.py"]) == [
        "gate.py cites missing VERSIONING.md"
    ]
    (root / "VERSIONING.md").write_text("# V\n", encoding="utf-8")
    (root / "gate.py").write_text("Rule: specs/arch.md#gone.\n", encoding="utf-8")
    assert broken_rule_refs(root, ["gate.py"]) == [
        "gate.py cites missing anchor specs/arch.md#gone"
    ]
