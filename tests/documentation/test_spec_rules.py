"""Authored specs keep their budget, frontmatter, rule IDs, and layer table.

The frontmatter, size, and rule-presence checks start once ``specs/contracts/``
exists. The other checks run on every tree.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.contract

REPO = Path(__file__).resolve().parents[2]
SPEC_BUDGET = 25_600
STATUSES = {"implemented"}
RULE_ID = re.compile(r"^[A-Z]+-[A-Z0-9-]+-\d+$")
# A bold hyphenated token at a paragraph start, such as **B-PRESENCE-2.**
RULE_START = re.compile(r"^(?:<a id=\"[^\"]*\"></a>\s*)?\*\*(\w+(?:-\w+)+)\.\*\*")
SPEC_MARKER = re.compile(r"pytest\.mark\.spec\(\s*[\"']([^\"']+)[\"']")
CODE_PATH = re.compile(r"`([^`\s]+)`")
LINK_TARGET = re.compile(r"\]\(\s*<?([^)\s>]+)")
FENCE = re.compile(r"^\s*(```|~~~)")
RULED_SPECS = ("specs/fault-lifecycle.md", "specs/architecture.md")
RULE_DOC = "specs/README.md"


def _gate(violations: list[str], fix: str, rule: str = RULE_DOC) -> str:
    return "\n".join([*sorted(violations), f"Fix: {fix}.", f"Rule: {rule}."])


def authored_specs(root: Path) -> list[Path]:
    """Hand-written specs: not the router README, generated views, or proposals."""
    specs = root / "specs"
    return sorted(
        path
        for path in specs.rglob("*.md")
        if path != specs / "README.md"
        and path.relative_to(specs).parts[0] not in {"generated", "proposals"}
    )


def prose(text: str) -> str:
    """Drop fenced code blocks so examples are not read as rules or links."""
    kept, fenced = [], False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            kept.append(line)
    return "\n".join(kept)


def frontmatter(text: str) -> dict | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 3)
    if end < 0:
        return None
    data = yaml.safe_load(text[4:end])
    return data if isinstance(data, dict) else None


def _exists(root: Path, path: str) -> bool:
    path = path.split("::")[0]
    return any(root.glob(path)) if "*" in path else (root / path).exists()


def oversized_specs(root: Path, budget: int = SPEC_BUDGET) -> list[str]:
    return [
        f"{path.relative_to(root)} has {size} bytes"
        for path in authored_specs(root)
        if (size := len(path.read_bytes())) > budget
    ]


def frontmatter_problems(root: Path) -> list[str]:
    problems = []
    for path in authored_specs(root):
        rel = path.relative_to(root)
        meta = frontmatter(path.read_text(encoding="utf-8"))
        if meta is None:
            problems.append(f"{rel} has no YAML frontmatter")
            continue
        for key in ("scope", "tests"):
            value = meta.get(key)
            if not isinstance(value, list) or not value:
                problems.append(f"{rel}: {key} is not a non-empty list")
                continue
            missing = [item for item in value if not _exists(root, str(item))]
            if missing:
                problems.append(f"{rel}: {key} names missing paths {missing}")
        if meta.get("status") not in STATUSES:
            problems.append(f"{rel}: status {meta.get('status')!r} not in {STATUSES}")
    return problems


def spec_rules(root: Path) -> dict[str, list[tuple[str, str]]]:
    """Map each spec path to (rule ID, rule paragraph) pairs."""
    rules: dict[str, list[tuple[str, str]]] = {}
    for path in authored_specs(root):
        for paragraph in re.split(r"\n\s*\n", prose(path.read_text(encoding="utf-8"))):
            if match := RULE_START.match(paragraph.strip()):
                rel = path.relative_to(root).as_posix()
                rules.setdefault(rel, []).append((match.group(1), paragraph))
    return rules


def rule_problems(root: Path) -> list[str]:
    problems, seen = [], set()
    for rel, rules in spec_rules(root).items():
        for rule_id, paragraph in rules:
            if not RULE_ID.match(rule_id):
                problems.append(f"{rel}: {rule_id!r} does not match {RULE_ID.pattern}")
            if rule_id in seen:
                problems.append(f"{rel}: {rule_id} is not unique")
            seen.add(rule_id)
            checked = re.search(r"Checked by:(.*)", paragraph, re.S)
            unverified = re.search(r"Unverified:\s*\S", paragraph)
            if checked:
                paths = CODE_PATH.findall(checked.group(1))
                missing = [p for p in paths if not _exists(root, p)]
                if not paths or missing:
                    problems.append(f"{rel}: {rule_id} checks missing tests {missing}")
            elif not unverified:
                problems.append(
                    f"{rel}: {rule_id} has no 'Checked by:' or 'Unverified:'"
                )
    return problems


def specs_without_rules(root: Path) -> list[str]:
    ruled = set(spec_rules(root))
    wanted = [
        p.relative_to(root).as_posix()
        for p in sorted((root / "specs/contracts").glob("*.md"))
        if p.name != "README.md"
    ]
    wanted += [rel for rel in RULED_SPECS if (root / rel).exists()]
    return [f"{rel} declares no rule IDs" for rel in wanted if rel not in ruled]


def orphan_spec_markers(root: Path, ignore: tuple[Path, ...] = ()) -> list[str]:
    known = {rule_id for rules in spec_rules(root).values() for rule_id, _ in rules}
    orphans = []
    for path in sorted((root / "tests").rglob("*.py")):
        if path in ignore:
            continue
        for rule_id in SPEC_MARKER.findall(path.read_text(encoding="utf-8")):
            if rule_id not in known:
                orphans.append(f"{path.relative_to(root)} marks unknown rule {rule_id}")
    return orphans


def layer_table_problems(root: Path, layers) -> list[str]:
    """Each LAYERS tuple matches one row of the architecture layer table, in order."""
    text = (root / "specs/architecture.md").read_text(encoding="utf-8")
    section = text.partition("## Package layering and ownership")[2]
    table = re.search(r"(?:^\|.*\n?)+", section, re.M)
    rows = [
        line
        for line in (table.group(0).splitlines() if table else [])
        if not re.match(r"^\|[\s|:-]+\|$", line)
    ][1:]
    if len(rows) != len(layers):
        return [f"The layer table has {len(rows)} rows, LAYERS has {len(layers)}"]
    problems = []
    for index, (row, names) in enumerate(zip(rows, layers, strict=True)):
        for name in names:
            token = "`src/agent/`" if name == "agent" else f"`nika.{name}`"
            if token not in row:
                problems.append(f"Layer row {index} does not name {token}")
    return problems


def proposal_links(root: Path) -> list[str]:
    """Shipped docs and specs that link into ``specs/proposals/``."""
    allowed = {root / "specs/README.md", root / "AGENTS.md"}
    proposals = (root / "specs/proposals").resolve()
    files = [*root.glob("*.md"), *(root / "docs").rglob("*.md"), *authored_specs(root)]
    found = []
    for path in files:
        if path in allowed:
            continue
        for target in LINK_TARGET.findall(prose(path.read_text(encoding="utf-8"))):
            if "://" in target or target.startswith(("#", "mailto:")):
                continue
            resolved = (path.parent / target.split("#")[0]).resolve()
            if resolved == proposals or proposals in resolved.parents:
                found.append(f"{path.relative_to(root)} links to {target}")
    return found


# Repository checks.


def test_authored_specs_stay_within_budget() -> None:
    problems = oversized_specs(REPO)
    assert not problems, _gate(
        problems,
        f"split the spec by contract or move tables to specs/generated/ to stay "
        f"under {SPEC_BUDGET} bytes",
    )


def test_authored_specs_declare_scope_tests_and_status() -> None:
    problems = frontmatter_problems(REPO)
    assert not problems, _gate(
        problems,
        "start each authored spec with YAML frontmatter that lists existing scope "
        "globs, existing test paths, and status: implemented",
    )


def test_spec_rule_ids_are_unique_and_checked() -> None:
    problems = rule_problems(REPO) + specs_without_rules(REPO)
    assert not problems, _gate(
        problems,
        "give each rule a unique ID such as B-PRESENCE-2, then add 'Checked by: "
        "`tests/...`' with an existing test, or 'Unverified: <reason>'",
    )


def test_spec_markers_name_existing_rules() -> None:
    problems = orphan_spec_markers(REPO, ignore=(Path(__file__).resolve(),))
    assert not problems, _gate(
        problems,
        "use the rule ID from a spec in @pytest.mark.spec, or restore the rule",
    )


def test_architecture_layer_table_matches_layers() -> None:
    from tests.ci.test_authoring_boundaries import LAYERS

    problems = layer_table_problems(REPO, LAYERS)
    assert not problems, _gate(
        problems,
        "keep one layer table row per LAYERS tuple, in the same order, naming "
        "each package as `nika.<package>`",
        "specs/architecture.md#package-layering-and-ownership",
    )


def test_shipped_docs_do_not_link_to_proposals() -> None:
    problems = proposal_links(REPO)
    assert not problems, _gate(
        problems,
        "link the implemented contract in specs/ instead. Only specs/README.md and "
        "AGENTS.md index proposals",
    )


# Synthetic checks: each rule checker passes and fails on purpose.


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


GOOD_SPEC = (
    "---\nscope: [src/a/**]\ntests: [tests/test_a.py]\nstatus: implemented\n---\n"
    "# Spec\n\n**B-PRESENCE-2.** The engine records presence first.\n"
    "Checked by: `tests/test_a.py::test_x`.\n\n"
    '<a id="B-PRESENCE-3"></a>\n**B-PRESENCE-3.** A gap. Unverified: needs a lab.\n\n'
    "```\n**NOT-A-RULE-1.** inside a code block\n```\n"
)
BASE_TREE = {
    "specs/README.md": "x" * (SPEC_BUDGET + 1),
    "specs/generated/big.md": "x" * (SPEC_BUDGET + 1),
    "specs/contracts/a.md": GOOD_SPEC,
    "specs/architecture.md": GOOD_SPEC.replace("PRESENCE", "LAYER"),
    "src/a/x.py": "",
    "tests/test_a.py": 'import pytest\n\n@pytest.mark.spec("B-PRESENCE-2")\ndef test_x(): ...\n',
}


def test_synthetic_good_tree_passes(tmp_path: Path) -> None:
    root = _write(tmp_path, BASE_TREE)
    assert [p.name for p in authored_specs(root)] == ["architecture.md", "a.md"]
    assert oversized_specs(root) == []
    assert frontmatter_problems(root) == []
    assert rule_problems(root) == []
    assert specs_without_rules(root) == []
    assert orphan_spec_markers(root) == []
    assert proposal_links(root) == []


def test_synthetic_budget_and_frontmatter_fail(tmp_path: Path) -> None:
    big = GOOD_SPEC.replace("B-PRESENCE", "C-BIG") + "x" * SPEC_BUDGET
    root = _write(
        tmp_path,
        {
            **BASE_TREE,
            "specs/contracts/big.md": big,
            "specs/contracts/none.md": "# No frontmatter\n\n**D-NONE-1.** Unverified: x.\n",
            "specs/contracts/bad.md": "---\nscope: src/a\ntests: [tests/gone.py]\n"
            "status: draft\n---\n**E-BAD-1.** Unverified: x.\n",
        },
    )
    assert oversized_specs(root) == [f"specs/contracts/big.md has {len(big)} bytes"]
    assert frontmatter_problems(root) == [
        "specs/contracts/bad.md: scope is not a non-empty list",
        "specs/contracts/bad.md: tests names missing paths ['tests/gone.py']",
        "specs/contracts/bad.md: status 'draft' not in {'implemented'}",
        "specs/contracts/none.md has no YAML frontmatter",
    ]


def test_synthetic_rule_problems_fail(tmp_path: Path) -> None:
    bad = (
        "**B-PRESENCE-2.** Duplicate. Unverified: x.\n\n"
        "**bad-id.** Lowercase. Unverified: x.\n\n"
        "**C-MISSING-1.** Checked by: `tests/gone.py`.\n\n"
        "**C-NOTHING-1.** No evidence.\n"
    )
    root = _write(tmp_path, {**BASE_TREE, "specs/contracts/b.md": bad})
    assert rule_problems(root) == [
        "specs/contracts/b.md: B-PRESENCE-2 is not unique",
        f"specs/contracts/b.md: 'bad-id' does not match {RULE_ID.pattern}",
        "specs/contracts/b.md: C-MISSING-1 checks missing tests ['tests/gone.py']",
        "specs/contracts/b.md: C-NOTHING-1 has no 'Checked by:' or 'Unverified:'",
    ]
    (root / "specs/contracts/c.md").write_text("# No rules\n", encoding="utf-8")
    (root / "specs/fault-lifecycle.md").write_text("# No rules\n", encoding="utf-8")
    assert specs_without_rules(root) == [
        "specs/contracts/c.md declares no rule IDs",
        "specs/fault-lifecycle.md declares no rule IDs",
    ]


def test_synthetic_orphan_marker_fails(tmp_path: Path) -> None:
    marker = 'import pytest\n\n@pytest.mark.spec("B-GONE-9")\ndef test_y(): ...\n'
    root = _write(tmp_path, {**BASE_TREE, "tests/test_b.py": marker})
    assert orphan_spec_markers(root) == ["tests/test_b.py marks unknown rule B-GONE-9"]


def test_synthetic_layer_table(tmp_path: Path) -> None:
    table = (
        "# Arch\n\n## Package layering and ownership\n\n| Layer | Packages |\n"
        "| --- | --- |\n| Leaf | [`nika.config`](x), [`src/agent/`](y) |\n"
        "| Top | `nika.cli` |\n\n## Next\n\n| a | b |\n"
    )
    root = _write(tmp_path, {"specs/architecture.md": table})
    assert layer_table_problems(root, (("agent", "config"), ("cli",))) == []
    assert layer_table_problems(root, (("config",), ("tui",))) == [
        "Layer row 1 does not name `nika.tui`"
    ]
    assert layer_table_problems(root, (("config",),)) == [
        "The layer table has 2 rows, LAYERS has 1"
    ]


def test_synthetic_proposal_links(tmp_path: Path) -> None:
    link = "See [the design](proposals/0001-x.md).\n"
    root = _write(
        tmp_path,
        {
            **BASE_TREE,
            "specs/proposals/0001-x.md": "# Draft\n",
            "specs/README.md": link,
            "AGENTS.md": "[p](specs/proposals/0001-x.md)\n",
            "docs/guide.md": "[p](../specs/proposals/0001-x.md#goal)\n",
            "specs/contracts/d.md": "```\n[p](../proposals/0001-x.md)\n```\n",
        },
    )
    assert proposal_links(root) == [
        "docs/guide.md links to ../specs/proposals/0001-x.md#goal"
    ]
